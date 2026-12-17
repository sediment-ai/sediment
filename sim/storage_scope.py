# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exercise the capacity fixture's scoped SELECTs against experimental layouts."""

import argparse
import hashlib
import json
import os
import struct
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from itertools import islice
from pathlib import Path

from sediment_core import FactStore
from sediment_core.postgres_migrations import upgrade_database
from sediment_core.postgres_schema import inference_calls
from sediment_derive.mirror import MirrorManager
from sediment_export.bounded_training import project_training_bundle
from sediment_export.derived_bundle import (
    DerivationScope,
    build_derived_bundle_context,
    canonical_json_bytes,
)
from sqlalchemy import Select, create_engine, event, literal_column

from scripts.release_rehearsal import scratch_database

from .capacity_capture import ORG
from .capacity_storage import FIELDS, history, training_fixture
from .capacity_workload import START
from .inference_storage import LAYOUTS, configure, decode, fixture, supports_lz4
from .packing import STREAMS, Reader, drain, expression, setup
from .report_capacity import reports


def adapt(engine, layout, counts, compressed=None, *, recent=False, batched=False):
    """Transform typed SQLAlchemy projections, audit independent libpq origins."""
    combined = layout in ("whole", "split")
    native = layout in ("pglz", "lz4")
    with engine.connect() as conn:
        origins = {
            (oid, num): name
            for oid, num, name in conn.exec_driver_sql("""
        select attrelid,attnum,attname from pg_attribute
        where attrelid in ('inference_calls'::regclass,to_regclass('bodies'),to_regclass('recent'))
          and not attisdropped and attname in ('input_messages','output_messages','raw','body')""")
        }

    if not native:

        class ProjectionCompiler(engine.dialect.statement_compiler):
            def visit_function(self, func, **kw):
                if func.name == "octet_length":
                    col = next(iter(func.clauses))
                    if any(col is inference_calls.c[f] for f in FIELDS):
                        return f"inference_calls.{col.name}_bytes"
                return super().visit_function(func, **kw)

        engine.dialect.statement_compiler = ProjectionCompiler
        engine.clear_compiled_cache()

    @event.listens_for(engine, "before_execute", retval=True)
    def project(conn, stmt, multi, params, opts):
        if not isinstance(stmt, Select):
            return stmt, multi, params
        cols = list(stmt.selected_columns)
        positions = {
            i: f
            for i, col in enumerate(cols)
            for f in FIELDS
            if col is inference_calls.c[f]
        }
        if not native and positions:
            header = " || ".join(f"int4send(inference_calls.{f}_bytes)" for f in FIELDS)
            body = (
                "inference_calls.body"
                if layout == "whole"
                else "(select body from bodies where bodies.inference_call_id=inference_calls.inference_call_id)"
            )
            for i, f in positions.items():
                expr = f"int4send(inference_calls.{f}_bytes) || inference_calls.{f}"
                if layout in STREAMS:
                    expr = expression(layout, f, recent=recent, batched=batched)
                if combined:
                    expr = (
                        f"{header} || {body}" if i == min(positions) else "null::bytea"
                    )
                cols[i] = literal_column("(" + expr + ")").label(f)
            stmt = stmt.with_only_columns(*cols, maintain_column_froms=True)
        return stmt.execution_options(payload_positions=positions), multi, params

    @event.listens_for(engine, "after_cursor_execute")
    def observe(conn, cursor, sql, params, context, many):
        if not cursor.description or context.execution_options.get("storage_digest"):
            return
        counts["queries"] += 1
        pg = cursor.pgresult
        actual = {
            i: origins[pg.ftable(i), pg.ftablecol(i)]
            for i in range(pg.nfields)
            if (pg.ftable(i), pg.ftablecol(i)) in origins
        }
        positions = (
            context.compiled.statement.get_execution_options().get(
                "payload_positions", {}
            )
            if context.compiled
            else {}
        )
        if actual != (positions if native else {}):
            raise ValueError("unexpected payload projection")
        if not positions:
            return
        fields = list(positions.values())
        indices = list(positions)

        def factory(cur):
            names = [c.name for c in cur.description]
            if [names[i] for i in indices] != fields:
                raise ValueError("unexpected result columns")

            reader = (
                Reader(cur.connection, layout, counts) if layout in STREAMS else None
            )

            def convert(row):
                values = list(row)
                items = [row[i] for i in indices]
                if combined:
                    if not items[0]:
                        raise ValueError("missing body")
                    items = [*struct.unpack(">III", items[0][:12]), items[0][12:]]
                elif layout == "fields":
                    items = [
                        *(int.from_bytes(x[:4]) for x in items),
                        *(x[4:] for x in items),
                    ]
                data = (
                    [
                        reader.field(f, item)
                        for f, item in zip(fields, items, strict=True)
                    ]
                    if reader
                    else decode(layout, fields, items)
                )
                if compressed is not None and not reader:
                    if layout in ("pglz", "lz4"):
                        flags = compressed[row[names.index("inference_call_id")]]
                        for field, value in zip(fields, data, strict=True):
                            if flags[field]:
                                counts["compressed_fields"] += 1
                                counts["decompressed"] += len(value)
                    else:
                        counts["decompressed"] += sum(map(len, data)) + (
                            12 if combined else 0
                        )
                counts["logical"] += sum(map(len, data))
                counts["returned"] += sum(len(row[i] or b"") for i in indices)
                counts["records"] += 1
                for f, i in zip(fields, indices, strict=True):
                    value = data[FIELDS.index(f) if combined else fields.index(f)]
                    counts[f] += len(value)
                    values[i] = value.decode()
                return tuple(values)

            return convert

        cursor.row_factory = factory


def unrelated(engine, store, layout):
    prior = next(history(1)).model_copy(update={"model_call_id": None})
    store.store_inference_call(prior)
    with engine.begin() as conn:
        sql = conn.exec_driver_sql
        names = (
            sql(
                "select attname from pg_attribute where attrelid='inference_calls'::regclass and attnum>0 and not attisdropped order by attnum"
            )
            .scalars()
            .all()
        )
        cols = ",".join("'bulk-'||i" if n == "inference_call_id" else n for n in names)
        sql(
            f"insert into inference_calls select {cols} from inference_calls,generate_series(1,50000) i where inference_call_id=%s",
            (prior.inference_call_id,),
        )
        if layout == "split":
            sql(
                "insert into bodies select 'bulk-'||i,body from bodies,generate_series(1,50000) i where inference_call_id=%s",
                (prior.inference_call_id,),
            )
        sql("analyze inference_calls")


def run(engine, layout, root, large):
    if layout in STREAMS:
        setup(engine)
    else:
        configure(engine, layout)
    store = FactStore(engine)
    calls = list(islice(fixture("large"), 50) if large else fixture("smoke"))
    for call in calls:
        if not store.store_inference_call(call):
            raise ValueError("unexpected conflict")
    first = calls[0]
    training_fixture(store, first, root, 1)
    if layout in STREAMS:
        drain(engine, layout)
    unrelated(engine, store, layout)
    counts = Counter()
    adapt(engine, layout, counts)
    result = {}
    for name in ("model", "dpo", "sft", "concurrent"):
        counts.clear()
        start = time.perf_counter()
        if name == "model":
            data = canonical_json_bytes(reports(store, root)["model"]())
        elif name == "concurrent":

            def write():
                for call in list(history(51))[1:]:
                    if not store.store_inference_call(call):
                        raise ValueError("capture failure")
                return time.perf_counter()

            with ThreadPoolExecutor(1) as workers:
                writer = workers.submit(write)
                n = 0
                while not writer.done() or not n:
                    if store.read_session_inference_calls(ORG, first.session_id) != [
                        c.model_copy(update={"raw": {}})
                        for c in calls
                        if c.session_id == first.session_id
                    ]:
                        raise ValueError("Session mismatch")
                    n += 1
                counts["write_s"] = writer.result() - start
                counts["reads"] = n
            data = b"verified"
        else:
            with (
                build_derived_bundle_context(
                    store,
                    MirrorManager(str(root / "mirrors")),
                    ORG,
                    scope=DerivationScope(since=START, until=START + timedelta(days=1)),
                    temporary_parent=root,
                ) as bundle,
                project_training_bundle(
                    bundle, objective=name, temporary_parent=root
                ) as projection,
            ):
                data = b"".join(
                    canonical_json_bytes([r.split, r.body]) + b"\n"
                    for r in projection.rows
                )
                counts["rows"] = len(projection.rows)
        result[name] = dict(
            counts,
            seconds=time.perf_counter() - start,
            sha256=hashlib.sha256(data).hexdigest(),
        )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--large", action="store_true")
    parser.add_argument("--packing", action="store_true")
    args = parser.parse_args()
    results = {}
    for layout in ("pglz", *STREAMS) if args.packing else LAYOUTS:
        with (
            scratch_database(os.environ["SEDIMENT_TEST_DATABASE_URL"]) as url,
            tempfile.TemporaryDirectory() as tmp,
        ):
            upgrade_database(url)
            engine = create_engine(url, hide_parameters=True)
            try:
                if layout == "lz4" and not supports_lz4(engine):
                    continue
                results[layout] = run(engine, layout, Path(tmp), args.large)
                for key, value in results[layout].items():
                    if value["sha256"] != results["pglz"][key]["sha256"]:
                        raise ValueError("projection mismatch")
            finally:
                engine.dispose()
    args.output.write_text(
        json.dumps(
            dict(
                revision=subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], text=True
                ).strip(),
                large=args.large,
                layouts=results,
            ),
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    main()
