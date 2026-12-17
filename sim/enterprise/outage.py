# SPDX-License-Identifier: AGPL-3.0-or-later
"""One owned crash during capture and explicit replay of uncertain deliveries."""

import time
from threading import Lock
from itertools import batched
from types import SimpleNamespace

from sediment_cli import delivery

from sim.capacity_capture import ORG
from sim.reliability.cluster import require
from sim.reliability.ledger import check_receipt


class Outage:
    def __init__(self, book, cluster):
        self.book = book
        self.cluster = cluster
        self.queue = book.root / "retry"
        self.pending = {}
        self.lock = Lock()

    def enqueue(self, i, key, request):
        require(
            delivery.enqueue(request, self.queue).status == "queued", "buffer refusal"
        )
        self.pending[i] = key, request.delivery_id

    def interrupt(self, epoch, delay):
        time.sleep(max(0, epoch + delay - time.monotonic()))
        with self.lock:
            start = time.monotonic()
            self.cluster.stop(crash=True)
            with self.cluster.offline():
                time.sleep(0.5)
            self.cluster.start()
            require(
                self.book.store.read_inference_calls(
                    ORG, inference_call_ids={self.book.first.inference_call_id}
                )
                == [self.book.first],
                "seed lost",
            )
            first = time.monotonic()
        return dict(
            stop_s=start - epoch, read_s=first - epoch, restart_read_s=first - start
        )

    def drain(self, events, epoch):
        start = time.monotonic()
        state = delivery.status(self.queue)
        require(state["pending"] == len(self.pending) > 0, "missed outage")
        require(
            set(self.pending)
            == {
                i
                for _, i, _, _, _, v in events
                if v in ("retryable_http", "transport_failure")
            },
            "pending ledger",
        )
        committed = set()
        for chunk in batched(self.pending.values(), 32):
            committed.update(
                f.inference_call_id
                for f in self.book.store.read_inference_calls(
                    ORG, inference_call_ids={key for key, _ in chunk}
                )
            )
        while delivery.status(self.queue)["pending"]:
            require(time.monotonic() - start < 30, "replay timeout")
            batch = delivery.replay(self.queue)
            require(batch["attempted"] == batch["acknowledged"] > 0, "replay failed")
        end = time.monotonic()
        final = delivery.status(self.queue)
        require(
            sum(final["receipts"].values()) == len(self.pending)
            and not final["blocked"],
            "terminal receipts",
        )
        # Compare terminal receipts against the pre-replay storage boundary.
        for key, did in self.pending.values():
            item = (
                SimpleNamespace(inference_call_id=key),
                SimpleNamespace(delivery_id=did),
            )
            check_receipt(self.queue, item, key not in committed)
        return dict(
            committed_before_replay=len(committed),
            remaining=final["pending"],
            pending=state["pending"],
            pending_bytes=state["pending_bytes"],
            oldest_s=state["oldest_pending_age_seconds"],
            receipts=final["receipts"],
            drain_s=end - start,
            finished_s=end - epoch,
        )
