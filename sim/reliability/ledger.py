# SPDX-License-Identifier: AGPL-3.0-or-later
"""Build expected evidence before delivery. Never derive intent from receipts."""

import hashlib
import json
import os
import sqlite3
import threading
from collections import Counter
from contextlib import closing
from dataclasses import replace
from itertools import batched
from uuid import UUID, uuid5

from sediment_cli import delivery
from sediment_core import ToolCallPart

from sim.capacity_capture import ORG, capture_id, expected
from sim.capacity_storage import decisions, training_fixture
from sim.capacity_workload import instant, payloads

from .cluster import require


def reconcile(wanted, actual):
    require(
        Counter(wanted.keys()) == Counter(f.inference_call_id for f in actual),
        "missing, extra or duplicate Fact",
    )
    require(
        all(wanted[f.inference_call_id] == f for f in actual),
        "redacted content mismatch",
    )


def check_receipt(queue, item, stored):
    """A terminal transport receipt must match the intended Fact and clear its body."""
    fact, request = item
    with closing(
        sqlite3.connect(f"file:{queue}/delivery.sqlite3?mode=ro", uri=True)
    ) as db:
        row = db.execute(
            "select status,fact_id,stored,body from deliveries where delivery_id=?",
            (request.delivery_id,),
        ).fetchone()
        require(
            row == ("acknowledged", fact.inference_call_id, stored, None),
            "local receipt mismatch",
        )


class Ledger:
    def __init__(self, store, root):
        self.store = store
        self.root = root
        self.calls = {}
        self.absent = set()
        self.receipts = Counter()
        self.lock = threading.Lock()
        self.digest = hashlib.sha256()
        self.choices = []
        self.edits = []
        self.hidden = None

    def prepare(self, s, t, p):
        f = expected(p, s, t)
        body = json.dumps(
            dict(
                provider="litellm",
                payload=p,
                capture=dict(
                    id=str(capture_id(p)), observed_at=instant(s, t).isoformat()
                ),
            ),
            sort_keys=True,
        ).encode()
        self.digest.update(body)
        require(f.inference_call_id not in self.calls, "reused intent")
        self.calls[f.inference_call_id] = f
        return f, delivery.prepare_request(
            "gateway", os.environ["SEDIMENT_INGEST_URL"], body
        )

    def submit(self, item, stored=True):
        f, request = item
        result = delivery.send_once(request, env=os.environ)
        with self.lock:
            self.receipts[result.reason] += 1
        require(
            result.status == "acknowledged"
            and result.fact_id == f.inference_call_id
            and result.reason
            == ("gateway_stored" if result.stored else "gateway_duplicate")
            and (stored is None or result.stored is stored),
            "unexpected receipt " + result.reason,
        )
        return result

    def replay_natural_key(self, item):
        """Force the provider UNIQUE index to decide, independently of the primary key."""
        fact, request = item
        body = json.loads(request.body)
        body["capture"]["id"] = str(
            uuid5(UUID(body["capture"]["id"]), "second callback")
        )
        retry = json.dumps(body, sort_keys=True).encode()
        self.digest.update(retry)
        return self.submit((fact, replace(request, body=retry)), stored=False)

    def seed(self):
        for t, p in enumerate(payloads(0, 10)):
            self.submit(self.prepare(0, t, p))
        self.first = next(iter(self.calls.values()))
        head = training_fixture(self.store, self.first, self.root, 1)
        self.pushes = self.store.read_pushes(ORG)
        self.choices.extend(decisions(self.first, 1))
        control, _ = self.prepare(1, 0, next(payloads(1, 1)))
        self.calls.pop(control.inference_call_id)
        for i in range(2):
            f = control.model_copy(
                update=dict(model_call_id=None, inference_call_id=f"keyless-{i}")
            )
            self.calls[f.inference_call_id] = f
            require(self.store.store_inference_call(f), "keyless declined")
        self.hidden = f.inference_call_id
        self.store.quarantine_fact(
            ORG, "inference_calls", self.hidden, reason="control"
        )
        self.audit = self.store.read_quarantine_log(ORG)
        self.observations = self.store.read_session_commit_observations(ORG)
        require(
            len(self.pushes) == len(self.audit) == len(self.observations) == 1,
            "seed history",
        )
        record = self.audit[0]
        require(
            record.fact_id == self.hidden
            and record.fact_table == "inference_calls"
            and record.action == "quarantine"
            and record.reason == "control",
            "incorrect quarantine",
        )
        obs = self.observations[0]
        require(
            obs.session_id == self.first.session_id
            and obs.commit_sha == head == self.pushes[0].after_sha
            and obs.source_push_id == self.pushes[0].push_id == "push-520",
            "incorrect attribution seed",
        )

    def check(self, engine):
        wanted = {key: f for key, f in self.calls.items() if key not in self.absent}
        for keys in batched(wanted, 64):
            ids = set(keys)
            reconcile(
                {k: self.calls[k] for k in ids},
                self.store.read_inference_calls(
                    ORG, include_quarantined=True, inference_call_ids=ids
                ),
            )
            reconcile(
                {k: wanted[k] for k in ids if k != self.hidden},
                self.store.read_inference_calls(ORG, inference_call_ids=ids),
            )
        require(self.store.read_pushes(ORG) == self.pushes, "Push mismatch")
        require(self.store.read_quarantine_log(ORG) == self.audit, "audit mismatch")
        require(
            self.store.read_session_commit_observations(ORG) == self.observations,
            "observation mismatch",
        )
        require(
            sorted(self.store.read_decisions(ORG), key=lambda f: f.decision_id)
            == sorted(self.choices, key=lambda f: f.decision_id),
            "decision mismatch",
        )
        require(
            sorted(
                self.store.read_edit_observations(ORG), key=lambda f: f.observation_id
            )
            == sorted(self.edits, key=lambda f: f.observation_id),
            "edit mismatch",
        )
        aliases = set()
        counts = {}
        for k, f in wanted.items():
            ids = {
                part.id
                for m in f.output_messages
                for part in m.parts
                if isinstance(part, ToolCallPart)
            }
            if f.model_call_id:
                ids.add(f.model_call_id)
            counts[k] = len(ids)
            aliases.update((ORG, k, n, i) for n, i in enumerate(sorted(ids)))
        with engine.connect() as c:
            sql = c.exec_driver_sql
            require(
                dict(
                    sql(
                        "select inference_call_id,call_alias_count from inference_calls"
                    ).all()
                )
                == counts,
                "unexpected calls",
            )
            require(
                set(sql("select org_id,session_id,user_id from sessions"))
                == {(ORG, f.session_id, f.user_id) for f in wanted.values()},
                "Session mismatch",
            )
            require(
                Counter(
                    sql(
                        "select org_id,inference_call_id,ordinal,call_id from inference_call_aliases"
                    )
                )
                == Counter(aliases),
                "alias mismatch",
            )
        return dict(
            calls=len(wanted),
            intended=len(self.calls),
            expected_absent=len(self.absent),
            aliases=len(aliases),
            keyless=2,
            hidden=1,
            decisions=len(self.choices),
            edits=len(self.edits),
            receipts=self.receipts.copy(),
            fixture_sha256=self.digest.hexdigest(),
        )
