# SPDX-License-Identifier: AGPL-3.0-or-later
"""Loopback gateway with a synthetic provider and deterministic callback clock."""

import contextvars
import json
import os
import secrets
import socket
import sys
import threading
import time
from contextlib import contextmanager
from importlib.util import module_from_spec, spec_from_file_location
from types import SimpleNamespace
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

import uvicorn
from sediment_capture import ADAPTERS
from sediment_cli import delivery
from sediment_core import GatewayProvider
from sediment_core.redaction import redact_fact

from .capacity_workload import CANARY, instant

ORG = "capacity"
current = contextvars.ContextVar("capture")


def capture_id(payload):
    return uuid5(NAMESPACE_URL, payload["litellm_call_id"])


def receipt_id(payload, session, turn):
    # Capture identity depends on tenant and callback UUID. Avoid a second
    # normalization and redaction of the growing history inside the timer.
    return (
        ADAPTERS[GatewayProvider.LITELLM]
        .normalize(
            {},
            session_id=payload["trace_id"],
            user_id=payload["end_user"],
            org_id=ORG,
            capture_id=capture_id(payload),
            observed_at=instant(session, turn),
        )
        .inference_call_id
    )


def same_calls(stored, calls):
    """Compare everything but the receipt time, which the server assigns."""
    return [
        fact.model_copy(update={"captured_at": call.captured_at})
        for fact, call in zip(stored, calls, strict=True)
    ] == calls


def expected(payload, session, turn):
    fact = ADAPTERS[GatewayProvider.LITELLM].normalize(
        payload,
        session_id=payload["trace_id"],
        user_id=payload["end_user"],
        org_id=ORG,
        capture_id=capture_id(payload),
        observed_at=instant(session, turn),
    )
    # The synthetic history was received when it was observed.
    fact = fact.model_copy(update={"captured_at": fact.observed_at})
    clean, _ = redact_fact(fact)
    if CANARY in clean.model_dump_json() or clean == fact:
        raise ValueError("redaction control failed")
    return clean


def observe(request, *, env):
    started = time.perf_counter()
    with current.get()[3].delivery():
        receipt = delivery.deliver(request, env=env)
    current.get()[2].append((receipt, time.perf_counter() - started))
    return receipt


def callback():
    spec = spec_from_file_location("capacity_callback", "litellm/sediment_callback.py")
    module = module_from_spec(spec)
    with patch.dict(
        sys.modules,
        {
            "litellm.integrations.custom_logger": SimpleNamespace(CustomLogger=object),
            "sediment_delivery": SimpleNamespace(
                prepare_request=delivery.prepare_request, deliver=observe
            ),
        },
    ):
        spec.loader.exec_module(module)
    module.uuid4 = lambda: current.get()[0]
    module.datetime = SimpleNamespace(now=lambda tz: current.get()[1])
    return module.handler


@contextmanager
def gateway(store, url):
    token = secrets.token_hex(24)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        env = {k: v for k, v in os.environ.items() if not k.startswith("SEDIMENT_")}
        env.update(
            SEDIMENT_ORG_ID=ORG,
            SEDIMENT_DATABASE_URL=url,
            SEDIMENT_DEV_MODE="true",
            SEDIMENT_GATEWAY_INGEST_TOKEN=token,
            SEDIMENT_INGEST_TOKENS=json.dumps(
                {"gateway": {"scope": "ingest:gateway", "token": token}}
            ),
            SEDIMENT_INGEST_URL=f"http://127.0.0.1:{sock.getsockname()[1]}",
        )
        with patch.dict(os.environ, env, clear=True):
            from sediment_api.main import app

            app.state.fact_store = store
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    lifespan="off",
                    access_log=False,
                    log_level="error",
                    log_config=None,
                )
            )
            worker = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True
            )
            handler = callback()
            worker.start()
            try:
                for _ in range(500):
                    if server.started:
                        break
                    time.sleep(0.01)
                else:
                    raise RuntimeError("gateway startup failed")
                yield handler
            finally:
                server.should_exit = True
                worker.join(10)
                handler.close_delivery()


async def send(handler, payload, session, turn, clock):
    receipts = []
    current.set((capture_id(payload), instant(session, turn), receipts, clock))
    started = time.perf_counter()
    await handler.async_log_success_event(
        {"standard_logging_object": payload}, None, None, None
    )
    elapsed = time.perf_counter() - started
    if not receipts:
        return "missing", elapsed, None, None
    receipt, ack = receipts[0]
    kind = {"gateway_stored": "accepted", "gateway_duplicate": "duplicate"}.get(
        receipt.reason,
        "refused" if receipt.status in ("blocked", "declined", "skipped") else "failed",
    )
    return kind, elapsed, ack, receipt.fact_id
