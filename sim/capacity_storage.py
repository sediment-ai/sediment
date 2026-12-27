# SPDX-License-Identifier: AGPL-3.0-or-later
"""Physical measurements and independent, lossless offline codec trials."""

import hashlib
import os
import random
import subprocess
import time
from datetime import timedelta
from uuid import NAMESPACE_URL, uuid5

import zstandard as zstd
import sqlalchemy
from sediment_core.postgres_engine import _serialize_json
from sediment_core import (
    CIOutcome,
    DeveloperDecision,
    GatewayProvider,
    InferenceCall,
    Push,
    SessionCommitObservation,
)
from sediment_derive.mirror import MirrorManager
from sqlalchemy.engine import make_url

from scripts.release_rehearsal import scratch_database

from .capacity_capture import ORG
from .capacity_workload import group_turns, instant, proposal
from .gen_repo import _Repo

MIB = 1024**2
FIELDS = ("input_messages", "output_messages", "raw")


def history(count):
    for index in range(count):
        key = f"prior-{index}"
        yield InferenceCall(
            org_id=ORG,
            session_id=f"prior-{index // 50}",
            gateway_provider=GatewayProvider.LITELLM,
            model_call_id=key,
            inference_call_id=str(uuid5(NAMESPACE_URL, key)),
            observed_at=instant(1, index % 50) - timedelta(days=29),
            captured_at=instant(1, index % 50) - timedelta(days=29),
            input_messages=[],
            output_messages=[],
        )


def sizes(engine):
    with engine.connect() as conn:
        row = conn.exec_driver_sql(
            """
        SELECT sum(pg_table_size(c.oid) - coalesce(pg_total_relation_size(c.reltoastrelid),0)),
        sum(pg_indexes_size(c.oid)),sum(coalesce(pg_total_relation_size(c.reltoastrelid),0)),
        sum(pg_total_relation_size(c.oid))
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind='r'
        """
        ).one()
        return dict(
            zip(
                ("heap_and_forks", "indexes", "toast_with_indexes", "total"),
                map(int, row),
                strict=True,
            )
        )


def create_engine(url, **options):
    """Open a plain engine that writes JSON exactly as the service does."""
    return sqlalchemy.create_engine(url, json_serializer=_serialize_json, **options)


class Codec:
    """Verify each frame incrementally without retaining the Session."""

    def __init__(self, metrics, target):
        self.metrics = metrics
        self.target = target
        self.compressor = zstd.ZstdCompressor(level=3)
        self.decoder = zstd.ZstdDecompressor()
        self.frame = None

    def append(self, data, last):
        start = time.thread_time_ns()
        if self.frame is None:
            self.frame = self.compressor.compressobj()
            self.size = 0
            self.original = hashlib.sha256()
            self.restored = hashlib.sha256()
            self.reader = self.decoder.decompressobj()
        packed = self.frame.compress(data)
        self.size += len(packed)
        done = last or self.size >= self.target
        if done:
            packed += self.frame.flush()
            self.frame = None
        self.metrics["encode_ns"] += time.thread_time_ns() - start
        self.original.update(data)
        start = time.thread_time_ns()
        # Feed small chunks so highly compressible frames cannot expand
        # into a whole Session in a single decompress call.
        for offset in range(0, len(packed), 1024):
            chunk = self.reader.decompress(packed[offset : offset + 1024])
            self.metrics["decode_ns"] += time.thread_time_ns() - start
            self.restored.update(chunk)
            start = time.thread_time_ns()
        self.metrics["bytes"] += len(packed)
        if done:
            if not self.reader.eof or self.original.digest() != self.restored.digest():
                raise ValueError("codec mismatch")
            self.metrics["frames"] += 1


def measure_session(conn, sid, report, group, calls):
    metrics = report["controls"][group]
    fields_codec = Codec(metrics["fields"], 0)
    codecs = [
        Codec(metrics[name], target)
        for name, target in (
            ("call", 0),
            ("1MiB", MIB),
            ("4MiB", 4 * MIB),
            ("16MiB", 16 * MIB),
            ("session", float("inf")),
        )
    ]
    rows = conn.exec_driver_sql(
        "SELECT input_messages::text,output_messages::text,raw::text FROM inference_calls WHERE session_id=%s AND org_id=%s ORDER BY observed_at,inference_call_id",
        (sid, ORG),
    )
    count = 0
    for count, row in enumerate(rows, 1):
        fields = [value.encode() for value in row]
        for key, data in zip(FIELDS, fields, strict=True):
            report["logical"][key] += len(data)
            metrics["logical"][key] += len(data)
            report["distribution"][key][len(data)] += 1
            fields_codec.append(data, True)
        record = b"".join(fields)
        for codec in codecs:
            codec.append(record, count == calls)
    if count != calls:
        raise ValueError("codec population mismatch")


def fingerprint(engine):
    digest = hashlib.sha256()
    with engine.connect().execution_options(yield_per=32) as conn:
        for table, key in (
            ("developer_decisions", "decision_id"),
            ("pushes", "push_id"),
            ("session_commit_observations", "observation_id"),
            ("sessions", "org_id,session_id"),
            ("inference_calls", "inference_call_id"),
            ("inference_call_aliases", "inference_call_id,ordinal"),
        ):
            for row in conn.exec_driver_sql(
                f"SELECT row_to_json(t)::text FROM {table} t ORDER BY {key}"
            ):
                digest.update(row[0].encode() + b"\n")
    return digest.hexdigest()


def native(url, *command):
    db = make_url(url)
    if db.query:
        raise ValueError("native clients require URL without query options")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env.update(
        PGHOST=db.host or "localhost",
        PGUSER=db.username or "",
        PGPASSWORD=db.password or "",
        PGPORT=str(db.port or 5432),
        PGDATABASE=db.database,
        PGCONNECT_TIMEOUT="10",
    )
    start = time.perf_counter()
    subprocess.run(command, env=env, check=True, timeout=3600)
    return time.perf_counter() - start


def backup(admin, url, engine, root):
    archive = root / "history.dump"
    dump = native(url, "pg_dump", "-Fc", "-f", archive)
    with scratch_database(admin) as target:
        restore = native(
            target, "pg_restore", "-e", "-d", make_url(target).database, archive
        )
        other = create_engine(target)
        try:
            if fingerprint(engine) != fingerprint(other):
                raise ValueError("restore mismatch")
        finally:
            other.dispose()
    return dict(
        bytes=archive.stat().st_size, dump_s=dump, restore_s=restore, verified=True
    )


def decisions(first, groups):
    for turn in group_turns(groups):
        yield DeveloperDecision(
            decision_id=f"choice-{turn}",
            org_id=ORG,
            session_id=first.session_id,
            user_id=first.user_id,
            agent_harness="claude-code",
            file_path=f"task_{turn}.py",
            verdict_kind="explicit_accept" if turn % 2 else "explicit_reject",
            interaction_mode="agent",
            call_ref_kind="tool_call",
            call_ref_id=f"tool-capacity/history/call-0-{turn}",
            occurred_at=instant(0, turn),
            captured_at=instant(0, turn),
        )


def ci_history(count):
    for index in range(count):
        yield CIOutcome(
            outcome_id=f"outcome-{index}",
            org_id=ORG,
            repository_provider="github",
            repository_host="github.com",
            repository_id="123",
            provider="github_actions",
            run_id=f"run-{index}",
            repo="synthetic/unrelated",
            commit_sha=f"{index + 1:040x}",
            branch="main",
            result="passed",
            captured_at=instant(1, index % 50),
        )


def training_fixture(store, first, root, groups):
    path = root / "source"
    path.mkdir()
    repo = _Repo(path, random.Random(520))
    repo.git("init", "-q", "-b", "main")
    for turn in group_turns(groups):
        repo.write(f"task_{turn}.py", proposal(turn))
    head = repo.commit("synthetic proposals")
    common = dict(
        org_id=ORG,
        repository_provider="github",
        repository_host="github.com",
        repository_id="520",
        repo="synthetic/tasks",
        captured_at=instant(0, 60),
    )
    push = Push(
        **common,
        push_id="push-520",
        provider="github",
        clone_url=str(path),
        ref="refs/heads/main",
        before_sha=None,
        after_sha=head,
    )
    store.store_push(push)
    store.store_session_commit_observation(
        SessionCommitObservation(
            **common,
            observation_id="obs-520",
            commit_sha=head,
            session_id=first.session_id,
        )
    )
    MirrorManager(str(root / "mirrors")).ensure(push)
    if not all(store.store_decisions(list(decisions(first, groups)))):
        raise ValueError("decision mismatch")
    return head
