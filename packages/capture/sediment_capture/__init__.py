# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sediment capture: translators that turn provider payloads into facts."""

from .events import (
    DeveloperDecisionEvent,
    EditObservationEvent,
    EventSkipReason,
    MAX_EVENTS_PER_BATCH,
    MAX_TEXT_BYTES,
    NativeEvent,
    NativeEventBatch,
    NativeEventsResult,
    RejectedEditEvent,
    RetryLinkageEvent,
    SessionCommitObservationEvent,
    validate_native_events,
)
from .gateway import ADAPTERS, LiteLLMAdapter
from .github import (
    PullRequestRevisionSkipReason,
    RepositoryCaptureSkipReason,
    parse_pull_request_merge,
    parse_pull_request_merge_result,
    parse_pull_request_revision,
    parse_push,
    parse_push_result,
    parse_repository_rename,
    parse_workflow_run,
    parse_workflow_run_result,
    sign_payload,
    verify_signature,
)
from .otlp import (
    OTLPCaptureResult,
    has_first_party_sediment_records,
    parse_otlp_decisions,
    parse_otlp_logs,
)
from .session_identity import SessionIdentity, resolve_identity

__all__ = [
    "ADAPTERS",
    "MAX_EVENTS_PER_BATCH",
    "MAX_TEXT_BYTES",
    "DeveloperDecisionEvent",
    "EditObservationEvent",
    "EventSkipReason",
    "LiteLLMAdapter",
    "NativeEvent",
    "NativeEventBatch",
    "NativeEventsResult",
    "OTLPCaptureResult",
    "PullRequestRevisionSkipReason",
    "RejectedEditEvent",
    "RepositoryCaptureSkipReason",
    "RetryLinkageEvent",
    "SessionCommitObservationEvent",
    "SessionIdentity",
    "has_first_party_sediment_records",
    "parse_otlp_decisions",
    "parse_otlp_logs",
    "parse_pull_request_merge",
    "parse_pull_request_merge_result",
    "parse_pull_request_revision",
    "parse_push",
    "parse_push_result",
    "parse_repository_rename",
    "parse_workflow_run",
    "parse_workflow_run_result",
    "resolve_identity",
    "sign_payload",
    "validate_native_events",
    "verify_signature",
]
