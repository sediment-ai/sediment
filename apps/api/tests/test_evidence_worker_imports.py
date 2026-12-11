# SPDX-License-Identifier: AGPL-3.0-or-later
"""Evidence execution in workers.py and routers/query.py loads no write or report modules."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
from pydantic import SecretStr

from sediment_api.config import settings

from test_context_query import TOKEN
from test_evidence_query import CALL, SESSION, _call, _ref


@pytest.mark.parametrize(
    "kind,payload",
    [
        ("evidence-inventory", {"session_id": SESSION}),
        (
            "evidence-manifest",
            {"session_id": SESSION, "inference_call_id": CALL},
        ),
        (
            "evidence-read",
            {"schema_version": 1, "session_id": SESSION, "references": [_ref()]},
        ),
        ("context-retrieve", {"schema_version": 1, "query": "goal"}),
        ("context-discover", {"schema_version": 1, "query": "goal"}),
        (
            "context-selected",
            {"schema_version": 1, "session_id": SESSION, "query": "goal"},
        ),
        ("context-evidence-inventory", {"session_id": SESSION}),
        (
            "context-evidence-manifest",
            {"session_id": SESSION, "inference_call_id": CALL},
        ),
        (
            "context-evidence-read",
            {"schema_version": 1, "session_id": SESSION, "references": [_ref()]},
        ),
    ],
)
def test_evidence_dispatch_needs_no_write_or_reporting_modules(
    client, monkeypatch, kind, payload
):
    monkeypatch.setattr(settings, "retrieval_token", SecretStr(TOKEN))
    monkeypatch.setattr(settings, "retrieval_session_id", SESSION)
    monkeypatch.setattr(settings, "retrieval_session_ids", None)
    client.app.state.fact_store.store_inference_call(_call())
    env = dict(os.environ)
    env.update(
        SEDIMENT_DATABASE_URL=settings.database_url.get_secret_value(),
        SEDIMENT_ORG_ID=settings.org_id,
        SEDIMENT_DEV_MODE="true",
        SEDIMENT_RETRIEVAL_TOKEN=TOKEN,
        SEDIMENT_RETRIEVAL_SESSION_ID=SESSION,
    )
    env.pop("SEDIMENT_RETRIEVAL_SESSION_IDS", None)
    script = (
        "import importlib.abc, json, sys\n"
        "class RejectUnrelated(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname.startswith(('alembic', 'mako', 'sediment_export', "
        "'sediment_api.routers.reports', 'sediment_api.routers.forge', "
        "'sediment_api.services.operational_reports')):\n"
        "            raise ImportError('evidence loaded an unrelated handler')\n"
        "sys.meta_path.insert(0, RejectUnrelated())\n"
        "import sediment_api.workers\n"
        "from sediment_api.config import settings\n"
        "from sediment_api.routers import query\n"
        "from sediment_core import EvidenceReference, FactStore\n"
        "from sediment_core.postgres_engine import create_postgres_engine\n"
        "kind, data = sys.argv[1], json.loads(sys.argv[2])\n"
        "engine = create_postgres_engine(settings.database_url.get_secret_value(), api_work=True)\n"
        "store = FactStore(engine)\n"
        "try:\n"
        "    if kind == 'context-discover':\n"
        "        response = query._run_context_discover(store, query.ContextDiscoveryRequest.model_validate(data))\n"
        "    elif kind == 'context-retrieve':\n"
        "        response = query._run_context_retrieve(store, query.ContextRetrievalRequest.model_validate(data))\n"
        "    elif kind == 'context-selected':\n"
        "        sel = query.ContextSelectedRequest.model_validate(data)\n"
        "        response = query._run_context_retrieve(store, sel, session_id=sel.session_id, scoped=True)\n"
        "    else:\n"
        "        scoped = kind.startswith('context-')\n"
        "        sub = kind.rsplit('-', 1)[-1]\n"
        "        refs = [EvidenceReference(**r) for r in data['references']] if 'references' in data else None\n"
        "        response = query._run_evidence(store, sub, data['session_id'], inference_call_id=data.get('inference_call_id'), references=refs, scoped=scoped)\n"
        "    assert response.status_code == 200, response.body\n"
        "    sys.stdout.buffer.write(response.body)\n"
        "finally:\n"
        "    engine.dispose()\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script, kind, json.dumps(payload)],
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    if kind.endswith("-read"):
        assert json.loads(completed.stdout)["items"][0]["part"]["arguments"] == {
            "huge": 2**100
        }
