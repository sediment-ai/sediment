# SPDX-License-Identifier: AGPL-3.0-or-later
"""Screen fresh physical layouts in disposable PostgreSQL 17 databases."""

import argparse
import base64
import hashlib
import json
import os
import random
import resource
import struct
import subprocess
import tempfile
import time
from pathlib import Path

import zstandard as zstd
from sediment_core import FactStore
from sediment_core.postgres_engine import _serialize_json
from sediment_core.postgres_migrations import upgrade_database
from sediment_core.postgres_schema import inference_calls
from sediment_core.store import INFERENCE_CALL_ROW_BYTES_LIMIT as LIMIT
from sqlalchemy import MetaData, Table, event, null
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url

from scripts.release_rehearsal import scratch_database

from .capacity_capture import expected
from .capacity_storage import create_engine, FIELDS, fingerprint, history, native, sizes
from .capacity_workload import payloads

PROFILES = dict(
    smoke=(6, 10, 2048),
    large=(6, 50, 20480),
    long=(6, 100, 512),
    small=(0, 0, 0),
    compact=(2, 20, 512),
    edge=(1, 1, 1),
    independent=(2, 25, 32768),
    allowance=(1, 32, 3840 * 1024),
)
LAYOUTS = ("pglz", "lz4", "fields", "whole", "split")


def pack(data):
    if not data:
        raise ValueError("empty storage record")
    if len(data) > LIMIT:
        raise ValueError("oversized record")
    return b"S1" + zstd.ZstdCompressor(level=3, write_checksum=True).compress(data)


def unpack(frame, size):
    error = "invalid storage record"
    if not frame or not frame.startswith(b"S1") or not 0 < size <= LIMIT:
        raise ValueError(error)
    try:
        params = zstd.get_frame_parameters(frame[2:])
        if (
            params.content_size != size
            or params.window_size > LIMIT
            or not params.has_checksum
        ):
            raise ValueError(error)
        return zstd.ZstdDecompressor().decompress(frame[2:], allow_extra_data=False)
    except zstd.ZstdError:
        raise ValueError(error) from None


def join_fields(values):
    return struct.pack(">III", *map(len, values)) + b"".join(values)


def supports_lz4(engine):
    with engine.connect() as conn:
        return conn.exec_driver_sql(
            "select 'lz4' = any(enumvals) from pg_settings where name='default_toast_compression'"
        ).scalar_one()


def configure(engine, layout):
    combined = layout in ("whole", "split")
    with engine.begin() as conn:
        sql = conn.exec_driver_sql
        if not sql("show server_version").scalar().startswith("17."):
            raise ValueError("requires PostgreSQL 17")
        if layout in ("pglz", "lz4"):
            for name in FIELDS:
                sql(
                    f"alter table inference_calls alter {name} set compression {layout}"
                )
            return
        for name in FIELDS:
            sql(
                f"alter table inference_calls drop {name}_bytes, drop {name}, add {name}_bytes integer not null check ({name}_bytes between 1 and {LIMIT})"
            )
        if layout == "split":
            sql(
                "create table bodies(inference_call_id text primary key references inference_calls, body bytea not null)"
            )
            sql("alter table bodies alter body set storage external")
        else:
            for name in ("body",) if combined else FIELDS:
                sql(f"alter table inference_calls add {name} bytea not null")
                sql(f"alter table inference_calls alter {name} set storage external")

    install_writer(engine, layout)


def install_writer(engine, layout, *, recent_range=None):
    if layout in ("pglz", "lz4"):
        return
    combined = layout in ("whole", "split")
    physical = Table("inference_calls", MetaData(), autoload_with=engine)

    # Rebuild just the receipt INSERT against the reflected experiment table.
    @event.listens_for(engine, "before_execute", retval=True)
    def encode(conn, stmt, multi, params, options):
        if not stmt.is_insert or stmt.table.name != "inference_calls":
            return stmt, multi, params
        values = stmt.compile(dialect=engine.dialect).params
        written = {c.name for c in inference_calls.c if c.computed is None}
        if multi or params or set(values) != written:
            raise ValueError("unsupported receipt insert")
        content = {f: values.pop(f) for f in FIELDS}
        data = [_serialize_json(content[f]).encode() for f in FIELDS]
        values.update({f + "_bytes": len(v) for f, v in zip(FIELDS, data, strict=True)})
        statement = (
            insert(physical)
            .on_conflict_do_nothing()
            .returning(physical.c.inference_call_id)
        )
        if recent_range is not None:
            minimum, maximum = recent_range
            i, o, r = data
            values.update(content)
            if len(i) + len(r) >= minimum and len(i) + len(o) + len(r) <= maximum:
                values.update(input_messages=null(), raw=null())
                statement = statement.execution_options(
                    recent_record=(values["inference_call_id"], i.decode(), r.decode())
                )
        elif layout == "split":
            statement = statement.execution_options(
                body_record=(values["inference_call_id"], pack(join_fields(data)))
            )
        elif combined:
            values["body"] = pack(join_fields(data))
        else:
            values.update({f: pack(v) for f, v in zip(FIELDS, data, strict=True)})
        return statement, [], values

    @event.listens_for(engine, "after_execute")
    def separate(conn, stmt, multi, params, opts, result):
        recent = stmt.get_execution_options().get("recent_record")
        if recent and result.rowcount:
            conn.exec_driver_sql("insert into recent values (%s,%s,%s)", recent)
        record = stmt.get_execution_options().get("body_record")
        if record and result.rowcount:
            conn.exec_driver_sql("insert into bodies values (%s,%b)", record)


def fixture(profile):
    if profile == "small":
        yield from history(1200)
        return
    sessions, turns, size = PROFILES[profile]
    for s in range(sessions):
        for t, p in enumerate(
            payloads(s, turns, size=512 if profile == "allowance" else size)
        ):
            if profile == "compact":
                p["messages"] = (
                    p["messages"][:2] + p["messages"][2:][-2 * (1 + t % 4) :]
                )
            if profile in ("independent", "allowance"):
                p["messages"] = p["messages"][:2]
                p["messages"][1] = dict(
                    p["messages"][1],
                    content=(
                        base64.b64encode(
                            random.Random(f"524/{s}/{t}").randbytes(size)
                        ).decode()
                        if profile == "independent"
                        else "line of synthetic output\n" * (size // 25)
                    ),
                )
            if profile == "edge":
                p["messages"][1]["content"] = "x" * (30 * 1024**2)
            yield expected(p, s, t)


def inventory(conn):
    result = {}
    for name in (
        conn.exec_driver_sql(
            "select tablename from pg_tables where schemaname='public' and tablename in ('inference_calls','inference_call_aliases','sessions','bodies','recent')"
        )
        .scalars()
        .all()
    ):
        result[name] = dict(
            conn.exec_driver_sql(
                """
        select pg_relation_size(oid) heap,pg_table_size(oid) table_bytes,
        pg_indexes_size(oid) indexes,pg_total_relation_size(oid) total,
        pg_relation_size(reltoastrelid) toast,pg_indexes_size(reltoastrelid) toast_indexes,
        (select json_object_agg(indexrelid::regclass::text,pg_relation_size(indexrelid))
         from pg_index where indrelid=c.oid) index_main
        from pg_class c where oid=%s::regclass""",
                (name,),
            )
            .mappings()
            .one()
        )
    return result


def columns(conn):
    result = {}
    for name, kind, storage in conn.exec_driver_sql(
        "select attname,atttypid::regtype::text,attstorage from pg_attribute where attrelid='inference_calls'::regclass and attnum>0 and not attisdropped"
    ).all():
        logical = (
            f"octet_length({name}::text)"
            if kind == "json"
            else f"octet_length({name})"
            if kind in ("text", "bytea")
            else f"pg_column_size({name})"
        )
        result[name] = dict(
            type=kind,
            storage=storage,
            **conn.exec_driver_sql(f"""
        select sum({logical}) logical,sum(pg_column_size({name})) stored,
        percentile_disc(0.5) within group(order by pg_column_size({name})) median,
        max(pg_column_size({name})) largest,
        count(*) filter(where pg_column_compression({name}) is not null) compressed
        from inference_calls""")
            .mappings()
            .one(),
        )
    return result


def latency(samples):
    values = sorted(samples)
    return {
        f"p{p}_ms": 1000 * values[(len(values) * p - 1) // 100] for p in (50, 95, 99)
    }


def projection(layout, fields):
    if layout in ("pglz", "lz4"):
        return ",".join(f"{field}::text" for field in fields), ""
    whole = layout in ("whole", "split")
    names = FIELDS if whole else fields
    lengths = [name + "_bytes" for name in names]
    return ",".join(
        lengths + (["body"] if whole else list(fields))
    ), " left join bodies using(inference_call_id)" if layout == "split" else ""


def decode(layout, fields, row):
    if layout in ("pglz", "lz4"):
        return tuple(x.encode() for x in row)
    if layout == "fields":
        return tuple(
            unpack(x, n)
            for x, n in zip(row[len(fields) :], row[: len(fields)], strict=True)
        )
    lengths = row[:3]
    if any(n <= 0 for n in lengths):
        raise ValueError("invalid lengths")
    record = unpack(row[3], sum(lengths) + 12)
    if struct.unpack(">III", record[:12]) != tuple(lengths):
        raise ValueError("invalid boundaries")
    data = record[12:]
    return tuple(data[sum(lengths[:i]) : sum(lengths[: i + 1])] for i in range(3))


def digest(conn, layout):
    cols, join = projection(layout, FIELDS)
    sha = hashlib.sha256()
    with conn.execution_options(yield_per=4).exec_driver_sql(
        f"select inference_call_id,{cols} from inference_calls{join} order by inference_call_id",
        execution_options={"storage_digest": True},
    ) as rows:
        for key, *row in rows:
            sha.update(key.encode())
            for value in decode(layout, FIELDS, row):
                sha.update(len(value).to_bytes(8, "big") + value)
    conn.execution_options(yield_per=None)
    return sha.hexdigest()


def probes(conn, layout):
    sql = conn.exec_driver_sql
    keys = sql(
        "select inference_call_id,org_id,gateway_provider,model_call_id,session_id from inference_calls order by inference_call_id"
    ).all()
    rng = random.Random(524)
    sample = rng.choices(keys, k=31 if len(keys) > 1 else 3)
    alias = sql(
        "select a.org_id,a.session_id,alias_kind,call_ref_id from inference_call_aliases a order by alias_kind desc,call_ref_id limit 1"
    ).one()
    session = sql(
        "select session_id from inference_calls order by observed_at desc,session_id limit 1"
    ).scalar()
    meta = "select inference_call_id,model,input_tokens,output_tokens from inference_calls where org_id=%s order by observed_at desc limit 1000"
    result = {
        "plan": sql(
            "explain (analyze,buffers,wal,format json) " + meta, (keys[0][1],)
        ).scalar()
    }
    with conn.connection.driver_connection.cursor(binary=True) as cur:

        def run(name, query, parameters, fields=()):
            times = []
            delivered = decoded = requested = count = frames = peak = 0
            cpu = time.process_time()
            for args in parameters:
                start = time.perf_counter()
                cur.execute(query, args)
                retained = 0
                for row in cur:
                    count += 1
                    if fields:
                        data = decode(layout, fields, row)
                        delivered += sum(
                            len(x)
                            if isinstance(x, bytes)
                            else len(x.encode())
                            if isinstance(x, str)
                            else 4
                            for x in row
                        )
                        retained += sum(map(len, data))
                        requested += sum(
                            len(x)
                            for f, x in zip(
                                FIELDS if len(data) == 3 else fields, data, strict=True
                            )
                            if f in fields
                        )
                        frames += 1 if layout in ("whole", "split") else len(fields)
                times.append(time.perf_counter() - start)
                decoded += retained
                peak = max(peak, retained)
            result[name] = dict(
                **latency(times),
                cpu_s=time.process_time() - cpu,
                queries=len(times),
                rows=count,
                returned_content=delivered,
                logical_processed=decoded,
                requested=requested,
                values=frames,
                max_query_logical=peak,
            )

        run("metadata", meta, [(k[1],) for k in sample])
        run(
            "natural",
            "select inference_call_id from inference_calls where org_id=%s and session_id=%s and gateway_provider=%s and model_call_id=%s",
            [(k[1], k[4], k[2], k[3]) for k in sample],
        )
        run(
            "alias",
            "select inference_call_id from inference_call_aliases where array[org_id,session_id,alias_kind,call_ref_id]=array[%s,%s,%s,%s]",
            [tuple(alias)] * 31,
        )
        for name, fields in [(f, (f,)) for f in FIELDS] + [
            ("full", FIELDS),
            ("context", FIELDS[:2]),
            ("session", FIELDS),
        ]:
            cols, join = projection(layout, fields)
            query = f"select {cols} from inference_calls{join} where org_id=%s and "
            if name == "session":
                run(
                    name,
                    query + "session_id=%s order by observed_at,inference_call_id",
                    [(keys[0][1], session)] * 3,
                    fields,
                )
            else:
                run(
                    name,
                    query + "inference_call_id=%s",
                    [(k[1], k[0]) for k in sample],
                    fields,
                )
    return result


def measure(admin, url, engine, profile, layout, root):
    configure(engine, layout)
    store = FactStore(engine)
    report = dict(before=inventory_engine(engine), baseline=sizes(engine))
    samples = []
    cpu = 0
    with engine.connect() as conn:
        sql = conn.exec_driver_sql
        report["settings"] = dict(
            sql(
                "select name,setting from pg_settings where name in ('server_version','block_size','shared_buffers','wal_compression','full_page_writes','default_toast_compression','synchronous_commit','fsync','wal_level','checkpoint_timeout','max_wal_size')"
            ).all()
        )
        lsn = sql("select pg_current_wal_insert_lsn()").scalar()
        for call in fixture(profile):
            start = time.perf_counter()
            clock = time.process_time()
            if not store.store_inference_call(call):
                raise ValueError("unexpected duplicate")
            cpu += time.process_time() - clock
            samples.append(time.perf_counter() - start)
        report.update(
            calls=len(samples),
            insert=latency(samples),
            insert_cpu_s=cpu,
            calls_s=len(samples) / sum(samples),
            wal=int(
                sql(
                    "select pg_wal_lsn_diff(pg_current_wal_insert_lsn(),%s)", (lsn,)
                ).scalar()
            ),
            after=inventory(conn),
        )
        report["growth"] = {
            k: v - report["baseline"][k] for k, v in sizes(engine).items()
        }
        report["columns"] = columns(conn)
        start = time.perf_counter()
        if store.store_inference_call(call):
            raise ValueError("duplicate stored")
        report["duplicate_ms"] = 1000 * (time.perf_counter() - start)
        conn.commit()
        conn.execution_options(isolation_level="AUTOCOMMIT")
        sql("vacuum analyze")
        report["maintained"] = inventory(conn)
        report["reads"] = probes(conn, layout)
        report["activity"] = [
            dict(r)
            for r in sql(
                "select relname,n_live_tup,n_dead_tup,n_tup_upd,n_tup_hot_upd,seq_scan,idx_scan from pg_stat_user_tables where n_live_tup>0"
            ).mappings()
        ]
    with engine.connect() as conn:
        report["payload_sha256"] = digest(conn, layout)
    archive = root / "db.dump"
    report["dump_s"] = native(url, "pg_dump", "-Fc", "-f", archive)
    report["backup"] = archive.stat().st_size
    with scratch_database(admin) as target:
        report["restore_s"] = native(
            target, "pg_restore", "-e", "-d", make_url(target).database, archive
        )
        other = create_engine(target)
        try:
            report["restored"] = inventory_engine(other)
            with other.connect() as conn:
                if digest(conn, layout) != report["payload_sha256"] or fingerprint(
                    engine
                ) != fingerprint(other):
                    raise ValueError("restore mismatch")
        finally:
            other.dispose()
    report["process_peak_rss"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return report


def inventory_engine(engine):
    with engine.connect() as conn:
        return inventory(conn)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=PROFILES)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    admin = os.environ["SEDIMENT_TEST_DATABASE_URL"]
    report = dict(
        profile=args.profile,
        dimensions=PROFILES[args.profile],
        seed=520,
        revision=subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip(),
        zstd=zstd.__version__,
        layouts={},
    )
    with tempfile.TemporaryDirectory() as root:
        for layout in LAYOUTS:
            with scratch_database(admin) as url:
                upgrade_database(url)
                engine = create_engine(url, hide_parameters=True)
                try:
                    if layout == "lz4" and not supports_lz4(engine):
                        report["unavailable"] = ["lz4"]
                        continue
                    results = measure(
                        admin, url, engine, args.profile, layout, Path(root)
                    )
                    report["layouts"][layout] = results
                    if (
                        results["payload_sha256"]
                        != report["layouts"]["pglz"]["payload_sha256"]
                    ):
                        raise ValueError("layout mismatch")
                finally:
                    engine.dispose()
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
