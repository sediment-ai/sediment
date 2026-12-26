# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fixed publication cohorts. Only the tiny rehearsal can execute locally."""

import argparse
import hashlib
import json
import math
import sqlite3
import struct
from dataclasses import dataclass
from itertools import batched
from collections import Counter
from uuid import NAMESPACE_URL, uuid5

from sediment_core import ToolCallPart
from sim.capacity_capture import ORG
from sim.capacity_workload import payloads
from sim.reliability.cluster import require


@dataclass(frozen=True)
class Cohort:
    engineers: int
    daily: int
    lanes: int
    duration: int
    turns: int = 50

    @property
    def calls(self):
        return self.engineers * self.daily * self.turns

    def schedule(self):
        require(self.engineers % self.lanes == 0, "partial lane group")
        for i in range(self.calls):
            block, pos = divmod(i, self.lanes * self.turns)
            turn, lane = divmod(pos, self.lanes)
            visit, user = divmod(block * self.lanes + lane, self.engineers)
            session = (
                (self.engineers * 100 + (user - 1) % self.engineers) * self.daily
                + visit
                + 1
            )
            yield i, i * self.duration / self.calls, session, user, turn, lane


DAY = Cohort(5000, 10, 100, 28800)
COHORTS = {
    "day": DAY,
    "qualification": Cohort(783, 2, 87, 900),
    "scaled": Cohort(4, 2, 4, 10),
}


def proof(shape):
    retry_owners = set()
    counts = bytearray(shape.engineers * shape.daily)
    digest = hashlib.sha256()
    for index, (i, due, s, user, t, _) in enumerate(shape.schedule()):
        offset = s - shape.engineers * 100 * shape.daily - 1
        require(
            i == index
            and due == index * shape.duration / shape.calls
            and 0 <= offset < len(counts)
            and counts[offset] == t
            and ((s - 1) // shape.daily + 1) % shape.engineers == user,
            "schedule drift",
        )
        if i % 1000 == 0:
            retry_owners.add(user)
        counts[offset] += 1
        digest.update(struct.pack(">IdIII", i, due, s, user, t))
    require(counts.count(shape.turns) == len(counts), "incomplete sessions")
    return dict(
        calls=sum(counts),
        retry_owners=len(retry_owners),
        sessions_used=len(counts),
        owners_generated=shape.engineers,
        schedule_sha256=digest.hexdigest(),
        last_due_s=due,
        planned_attempts=shape.calls + math.ceil(shape.calls / 1000),
    )


def fingerprint(f):
    return hashlib.sha256(
        json.dumps(f.model_dump(mode="json"), sort_keys=True).encode()
    ).digest()


class Stream:
    """Single serialized event writer. Keep only the active histories and queued bodies."""

    def __init__(self, root, book, shape, *, completed=None):
        self.shape = shape
        self.book = book
        self.db = db = sqlite3.connect(root / "events.db", check_same_thread=False)
        self.completed = completed
        db.executescript("""
        pragma cache_size=-32768;
        pragma page_size=4096;
        pragma max_page_count=1048576;
        pragma temp_store=FILE;
        """)
        if completed is not None:
            return
        db.executescript("""
        create table event(i integer, retry integer, due real, start real, finish real,
          reason text, key text, hash blob, bytes integer,wake real, primary key(i,retry),unique(key,retry)) without rowid;
        create table cohort(session integer primary key,sid text unique,owner text);
        """)
        self.written = self.wire_bytes = 0
        self.digest = hashlib.sha256()

    def arrivals(self):
        a = self.shape
        lanes = {}
        for i, due, s, user, t, lane in a.schedule():
            if not t:
                lanes[lane] = payloads(
                    s, a.turns, 539, developers=a.engineers, per_developer=a.daily
                )
            payload = next(lanes[lane])
            fact, req = self.book.prepare(s, t, payload)
            key = fact.inference_call_id
            self.book.calls.pop(key)
            require(
                fact.user_id == f"capacity/developer-{user:04d}"
                and fact.session_id == payload["trace_id"]
                and payload["litellm_call_id"] == f"capacity/history/call-{s}-{t}"
                and len(req.body) <= 524288,
                "unexpected intent",
            )
            self.digest.update(struct.pack(">I", len(req.body)))
            self.digest.update(req.body)
            item = (
                i,
                key,
                req.body,
                fingerprint(fact),
                s,
                t,
                fact.session_id,
                fact.user_id,
            )
            yield due, item, False
            if i % 1000 == 0:
                yield due, item, True

    def append(self, event):
        due, item, retry, start, end, reason = event
        i, key, body, h, s, t, sid, user, wake = item
        if not t and not retry:
            self.db.execute("insert into cohort values(?,?,?)", (s, sid, user))
        self.db.execute(
            "insert into event values(?,?,?,?,?,?,?,?,?,?)",
            (i, retry, due, start, end, reason, key, h, len(body), wake),
        )
        self.written += 1
        self.wire_bytes += len(body)
        require(self.wire_bytes <= 200 * 1024**3, "wire envelope")
        if self.written % 512 == 0:
            self.db.commit()

    def __iter__(self):
        return iter(
            self.db.execute(
                "select due,i,retry,start,finish,reason from event order by i,retry"
            )
        )

    def distribution(self, values):
        db = self.db
        db.execute("create table sample(v real)")
        db.executemany("insert into sample values(?)", ((v,) for v in values))
        db.execute("create table ordered as select v from sample order by v")
        n, total, maximum = db.execute(
            "select count(*),sum(v),max(v) from ordered"
        ).fetchone()
        result = dict(n=n)
        if n:
            result.update(total=total, maximum=maximum, mean=total / n)
            for p in (10, 50, 90, 95, 99):
                result[f"p{p}"] = db.execute(
                    "select v from ordered where rowid=?", (math.ceil(n * p / 100),)
                ).fetchone()[0]
        db.executescript("drop table ordered; drop table sample;")
        return result

    def summarize(self):
        self.db.commit()
        duration = self.shape.duration
        outcomes = Counter()
        rates = Counter(
            dict.fromkeys(
                ("scheduled", "started", "completed", "acknowledged", "new"), 0
            )
        )
        retries = pending = drain = 0
        backlog = [
            dict(at=duration * j / 20, pending=0, waiting=0, oldest_s=0)
            for j in range(1, 21)
        ]
        for due, _, retry, start, end, v in self:
            outcomes[v] += 1
            rates["scheduled"] += 1
            retries += retry
            if start is None:
                continue
            rates["started"] += start < duration
            rates["completed"] += end < duration
            rates["acknowledged"] += end < duration and v in (
                "gateway_stored",
                "gateway_duplicate",
            )
            rates["new"] += end < duration and v == "gateway_stored"
            pending += end >= duration
            drain = max(drain, end - duration)
            for j in range(int(due * 20 / duration), 20):
                b = backlog[j]
                if end < b["at"]:
                    break
                if due < b["at"]:
                    b["pending"] += 1
                    if start >= b["at"]:
                        b["waiting"] += 1
                        b["oldest_s"] = max(b["oldest_s"], b["at"] - due)
        return dict(
            scheduled=rates["scheduled"],
            retries=retries,
            outcomes=outcomes,
            per_s={k: v / duration for k, v in rates.items()},
            pending_at_end=pending,
            drain_s=drain,
            backlog=backlog,
            sha256=self.completed
            if self.completed is not None
            else self.digest.hexdigest(),
            scheduler_lag_ms=self.distribution(
                v for (v,) in self.db.execute("select wake from event")
            ),
            wire_bytes=self.db.execute("select sum(bytes) from event").fetchone()[0],
            lag_ms=self.distribution(
                (s - d) * 1000 for d, _, _, s, _, _ in self if s is not None
            ),
            response_ms=self.distribution(
                (e - s) * 1000 for _, _, _, s, e, _ in self if s is not None
            ),
            window_ack_ms=self.distribution(
                (e - d) * 1000
                for d, _, _, _, e, v in self
                if v in ("gateway_stored", "gateway_duplicate") and e < duration
            ),
            ack_ms=self.distribution(
                (e - d) * 1000
                for d, _, _, s, e, v in self
                if v in ("gateway_stored", "gateway_duplicate")
            ),
        )

    def verify(self):
        a = self.shape
        book = self.book
        require(
            self.db.execute(
                "select count(*),count(distinct owner) from cohort"
            ).fetchone()
            == (a.engineers * a.daily, a.engineers),
            "population mismatch",
        )
        rows = self.db.execute("""select e.i,e.due,e.key,e.hash,e.reason,r.reason,r.key,r.hash,r.due
            from event e left join event r on e.i=r.i and r.retry=1 where e.retry=0 order by e.i""")
        pairs = zip(a.schedule(), rows, strict=True)
        with book.store.read_snapshot() as snapshot:
            c = snapshot._connection
            for batch in batched(pairs, 32):
                wanted = {}
                for (i, due, s, user, t, _), (
                    index,
                    at,
                    key,
                    h,
                    v,
                    retry,
                    k,
                    rh,
                    rd,
                ) in batch:
                    require((index, at) == (i, due), "wrong intent")
                    if i % 1000 == 0:
                        require(
                            (k, rh, rd) == (key, h, due)
                            and {v, retry} == {"gateway_duplicate", "gateway_stored"},
                            "retry mismatch",
                        )
                    else:
                        require(
                            v == "gateway_stored" and retry is None, "missing receipt"
                        )
                    sid = f"capacity/history/session-{s:06d}"
                    if s % 3:
                        sid = str(uuid5(NAMESPACE_URL, sid))
                    wanted[key] = (
                        h,
                        f"capacity/history/call-{s}-{t}",
                        sid,
                        f"capacity/developer-{user:04d}",
                    )
                actual = snapshot.read_inference_calls(
                    ORG, inference_call_ids=set(wanted)
                )
                require(
                    len(actual) == len(wanted)
                    and {
                        f.inference_call_id: (
                            fingerprint(f),
                            f.model_call_id,
                            f.session_id,
                            f.user_id,
                        )
                        for f in actual
                    }
                    == wanted,
                    "redacted Fact mismatch",
                )
                aliases = []
                for f in actual:
                    keys = {
                        ("tool_call", p.id)
                        for m in f.output_messages
                        for p in m.parts
                        if isinstance(p, ToolCallPart)
                    }
                    if f.model_call_id:
                        keys.add(("model_call", f.model_call_id))
                    aliases.extend(
                        (f.inference_call_id, j, *ref)
                        for j, ref in enumerate(sorted(keys))
                    )
                found = c.exec_driver_sql(
                    "select inference_call_id,ordinal,alias_kind,call_ref_id from inference_call_aliases where org_id=%s and inference_call_id=any(%s)",
                    (ORG, list(wanted)),
                )
                require(sorted(found) == sorted(aliases), "alias mismatch")
            for group in batched(self.db.execute("select sid,owner from cohort"), 256):
                owners = c.exec_driver_sql(
                    "select session_id,user_id from sessions where org_id=%s and session_id=any(%s)",
                    (ORG, [k for k, _ in group]),
                )
                require(sorted(owners) == sorted(group), "owner mismatch")
            require(
                c.exec_driver_sql("select count(*) from inference_calls").scalar()
                == len(book.calls) + a.calls,
                "unknown storage",
            )
            require(
                not snapshot.read_inference_calls(
                    ORG, inference_call_ids={book.hidden}
                ),
                "hidden Fact exposed",
            )
        return a.calls


def options(name):
    from .__main__ import parser

    a = parser().parse_args([])
    for field in ("private_generator", "output", "execute"):
        delattr(a, field)
    shape = COHORTS[name]
    local = name == "scaled"
    vars(a).update(
        cohort=name,
        isolated=True,
        workers=2,
        pool_size=3,
        overflow=2,
        writers=8,
        duration=shape.duration,
        rate=shape.calls / shape.duration,
        engineers=shape.engineers,
        daily=shape.daily,
        mode="mixed",
        sessions=shape.lanes,
        read_ms=500 if local else 5000,
        export_ms=5000 if local else 30000,
        disk_gib=2 if local else 8,
        memory_gib=2 if local else 4,
        setup={"scaled": 120, "qualification": 600, "day": 10920}[name],
    )
    return a


def main():
    from .__main__ import execute_run, GIB

    p = argparse.ArgumentParser()
    p.add_argument("--cohort", choices=COHORTS, default="day")
    p.add_argument("--execute", action="store_true")
    p.add_argument("--output")
    args = p.parse_args()
    name = args.cohort
    r = proof(COHORTS[name])
    if not args.execute:
        print(json.dumps(r))
        return
    a = options(name)
    r.update(
        manifest=vars(a),
        version=2,
        status="UNTESTED",
        disk_bytes=a.disk_gib * GIB,
        memory_bytes=a.memory_gib * GIB,
        weekly_copy_bytes=4 * 1024**2,
        reserve=2 * GIB,
    )
    if name != "scaled":
        import resource
        import signal

        resource.setrlimit(resource.RLIMIT_AS, (4 * GIB, 4 * GIB))
        resource.setrlimit(resource.RLIMIT_FSIZE, (4 * GIB, 4 * GIB))
        signal.alarm(a.duration + a.setup)
    execute_run(a, r, name != "scaled", args.output, True)


if __name__ == "__main__":
    main()
