# SPDX-License-Identifier: AGPL-3.0-or-later
"""Paired warm direct probes before and after G publication."""

import hashlib
import json
import os
import random
import sys
import time
from collections import Counter
from pathlib import Path

from sediment_core import FactStore
from sediment_core.postgres_migrations import upgrade_database

from scripts.release_rehearsal import scratch_database

from .capacity_storage import create_engine, FIELDS
from .inference_storage import fixture, latency, pack, unpack
from .packing import Reader, drain, expression, setup


def probes(conn, packed):
    sql = conn.exec_driver_sql
    keys = sql(
        "select inference_call_id,org_id,session_id,gateway_provider,model_call_id from inference_calls order by inference_call_id"
    ).all()
    samples = random.Random(524).choices(keys, k=100)
    alias = tuple(
        sql(
            "select org_id,session_id,alias_kind,call_ref_id from inference_call_aliases where alias_kind='tool_call' order by call_ref_id limit 1"
        ).one()
    )
    result = {}
    with conn.connection.driver_connection.cursor(binary=True) as cur:

        def measure(name, query, args):
            times = []
            counts = Counter()
            sha = hashlib.sha256()
            cpu = time.thread_time()
            for params in args:
                start = time.perf_counter()
                cur.execute(query, params)
                rows = cur.fetchall()
                counts.update(queries=1, rows=len(rows))
                if name in FIELDS:
                    item = rows[0][0]
                    if packed:
                        value = Reader(cur.connection, "G", counts).field(name, item)
                    else:
                        value = item.encode()
                    counts.update(returned=len(item), requested=len(value))
                    rows = [(value,)]
                times.append(time.perf_counter() - start)
                for row in rows:
                    for value in row:
                        sha.update(
                            value if isinstance(value, bytes) else str(value).encode()
                        )
            result[name] = dict(
                latency(times),
                counts=dict(counts),
                cpu=time.thread_time() - cpu,
                sha256=sha.hexdigest(),
            )

        measure(
            "metadata",
            "select inference_call_id,model,input_tokens,output_tokens from inference_calls where org_id=%s order by observed_at desc,inference_call_id limit 1000",
            [(k[1],) for k in samples],
        )
        measure(
            "alias",
            "select inference_call_id from inference_call_aliases where array[org_id,session_id,alias_kind,call_ref_id]=array[%s,%s,%s,%s] order by inference_call_id",
            [alias] * 100,
        )
        measure(
            "model_call",
            "select inference_call_id from inference_calls where org_id=%s and session_id=%s and gateway_provider=%s and model_call_id=%s",
            [tuple(k[1:]) for k in samples],
        )
        for f in FIELDS:
            col = expression("G", f) if packed else f
            measure(
                f,
                f"select {col} from inference_calls where org_id=%s and inference_call_id=%s",
                [(k[1], k[0]) for k in samples],
            )
    return result


def outputs(conn):
    values = [
        r[0].encode()
        for r in conn.exec_driver_sql(
            "select output_messages from inference_calls order by inference_call_id"
        )
    ]
    sizes = {}
    for threshold in (0, 128, None):
        conn.exec_driver_sql(
            "create temp table outputs(v text)"
            if threshold is None
            else "create temp table outputs(v bytea)"
        )
        for value in values:
            v = (
                value.decode()
                if threshold is None
                else (b"T" + value if len(value) < threshold else pack(value))
            )
            conn.exec_driver_sql("insert into outputs values(%s)", (v,))
        restored = [
            v.encode()
            if isinstance(v, str)
            else v[1:]
            if v.startswith(b"T")
            else unpack(v, len(orig))
            for (v,), orig in zip(
                conn.exec_driver_sql("select v from outputs order by ctid"),
                values,
                strict=True,
            )
        ]
        if restored != values:
            raise ValueError("changed output")
        sizes[str(threshold)] = conn.exec_driver_sql(
            "select pg_total_relation_size('outputs')"
        ).scalar()
        conn.exec_driver_sql("drop table outputs")
    return sizes


def run(engine):
    setup(engine)
    store = FactStore(engine)
    for call in fixture("large"):
        if not store.store_inference_call(call):
            raise ValueError("duplicate")
    with engine.connect() as conn:
        result = dict(outputs=outputs(conn), recent=probes(conn, False))
    drain(engine, "G")
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql("vacuum analyze")
        result["packed"] = probes(conn, True)
    for path, data in result["recent"].items():
        if data["sha256"] != result["packed"][path]["sha256"]:
            raise ValueError("point mismatch")
    return result


if __name__ == "__main__":
    with (
        Path(sys.argv[1]).open("x") as out,
        scratch_database(os.environ["SEDIMENT_TEST_DATABASE_URL"]) as url,
    ):
        upgrade_database(url)
        engine = create_engine(url, hide_parameters=True)
        try:
            json.dump(run(engine), out)
        finally:
            engine.dispose()
