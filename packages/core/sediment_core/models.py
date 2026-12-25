# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Sediment fact models — the canonical shapes for everything persisted.

Facts are immutable records of things that happened (ADR 0001). Idempotency
is NOT modeled here: dedup is the fact store's job, enforced by UNIQUE
indexes (ADR 0003). Do not define fact shapes anywhere else.
"""

from __future__ import annotations

import uuid
import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    WithJsonSchema,
    field_validator,
    model_validator,
)

from .org import normalize_org_id


def _now() -> datetime:
    return datetime.now(UTC)


def _uuid() -> str:
    return str(uuid.uuid4())


# One definition for Python, PostgreSQL's btrim checks and the TypeScript client.
# Unicode spaces are part of an identity, so trimming can't merge two of them.
IDENTITY_TRIM_CHARACTERS = " \t\n\r"


def trim_identity(value: str) -> str:
    """Remove the canonical ASCII padding around an identity."""
    return value.strip(IDENTITY_TRIM_CHARACTERS)


def _scalar_identity(value: str) -> str:
    if "\x00" in value:
        raise ValueError("identity must not contain NUL or surrogate code points")
    if not value.isascii():
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(
                "identity must not contain NUL or surrogate code points"
            ) from None
    return value


# Publish the same restriction that the Python validator enforces. Empty
# sentinels and whitespace rules belong to each identity's own normalizer.
ScalarIdentity = Annotated[
    str,
    AfterValidator(_scalar_identity),
    WithJsonSchema({"type": "string", "pattern": r"^[^\u0000\uD800-\uDFFF]*$"}),
]


def _non_empty_id(v: str) -> str:
    v = trim_identity(v)
    if not v:
        raise ValueError("must be a non-empty id (ADR 0002)")
    return v


# Placeholder/empty session and user ids are banned (ADR 0002). Enforced at
# the schema so every construction site fails loudly — not only the paths
# that happen to route through the HTTP envelope's own min_length check.
# Ids are also stripped here: they are join keys, and a padded and an
# unpadded spelling of one id must not fragment into two sessions that never
# join. Whitespace padding is transport noise, not identity; the wire-faithful
# original stays in `raw`.
NonEmptyId = Annotated[ScalarIdentity, AfterValidator(_non_empty_id)]


_FORGE_HOST_RE = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
)
_PROVIDER_REPOSITORY_ID_RE = re.compile(r"[1-9][0-9]{0,19}")


def _forge_host(value: str) -> str:
    # str.lower() maps some non-ASCII letters to ASCII ones (U+212A becomes k).
    if not value.isascii():
        raise ValueError("forge host must be an ASCII DNS hostname without a port")
    value = value.lower()
    if len(value) > 253 or not _FORGE_HOST_RE.fullmatch(value):
        raise ValueError("forge host must be an ASCII DNS hostname without a port")
    return value


def _provider_repository_id(value: str) -> str:
    if not _PROVIDER_REPOSITORY_ID_RE.fullmatch(value):
        raise ValueError("repository ID must be canonical positive decimal text")
    return value


ForgeHost = Annotated[ScalarIdentity, AfterValidator(_forge_host)]
ProviderRepositoryId = Annotated[
    ScalarIdentity, AfterValidator(_provider_repository_id)
]

# Descriptive values share the identity trim and nonempty rules. The store
# replaces code points that PostgreSQL can't hold and records it (ADR 0032).
NonEmptyContent = Annotated[str, AfterValidator(_non_empty_id)]


CI_REASON_MAX_LENGTH = 4096


def _ci_reason(value: str) -> str:
    # Pydantic's native max_length rejects surrogates, which the store replaces.
    if len(value) > CI_REASON_MAX_LENGTH:
        raise ValueError(
            f"CI reason must have at most {CI_REASON_MAX_LENGTH} characters"
        )
    return value


CIReason = Annotated[
    str,
    AfterValidator(_ci_reason),
    WithJsonSchema({"type": "string", "maxLength": CI_REASON_MAX_LENGTH}),
]


_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def normalize_commit_sha(v: str) -> str:
    """Full-length commit sha, stripped and lowercased; raises ValueError
    otherwise. Public so the fail-soft capture parsers apply the same
    definition and skip-and-log instead of raising."""
    v = trim_identity(v).lower()
    if _COMMIT_SHA_RE.fullmatch(v) is None:
        raise ValueError("must be a full-length commit sha (40 or 64 hex chars)")
    return v


# The rule the types below implement: a field that is a join key, a
# dedup-index component, or the tenancy key gets a validated type, never a
# bare str.

# Tenancy key. Every boundary routes through normalize_org_id (org.py), so
# two spellings of one tenant cannot partition into two invisible tenants —
# a fact stored under "  ACME " would never appear in any read, derivation,
# export, or count for "acme".
OrgId = Annotated[ScalarIdentity, AfterValidator(normalize_org_id)]


def normalize_repo_slug(v: str) -> str:
    """``owner/repo``, stripped and lowercased; raises ValueError otherwise.
    Public so the fail-soft webhook parsers can degrade to None instead of
    raising."""
    v = trim_identity(v)
    # Forge names are ASCII. Lowercasing first could merge two spellings.
    if not v.isascii() or "\x00" in v:
        raise ValueError('must be an ASCII "owner/repo"')
    v = v.lower()
    owner, sep, name = v.partition("/")
    if not sep or not owner or not name or "/" in name:
        raise ValueError('must be "owner/repo"')
    return v


# repo is the CI-attach join key ((repo, commit_sha) in attachment.py), a
# uq_pushes_natural component, and a mirror directory name. Lowercased
# because GitHub treats owner/repo case-insensitively — two case spellings
# of one repo must not fragment the join.
# An absent name is None, never an empty string.
RequiredRepoSlug = Annotated[ScalarIdentity, AfterValidator(normalize_repo_slug)]


def _branch_name(v: str) -> str:
    # GitHub sends "main"; a vendor normalizing its own CI may send
    # "refs/heads/main". Those must land in one recovery lineage bucket
    # (recovery.py keys on branch), so the fully-qualified spelling is
    # normalized to the short one. Case is preserved — branch names are
    # case-sensitive. The loop makes this idempotent: the store re-validates
    # rows on read, so a validator must be a fixed point or a stored value
    # silently differs from its read-back. A branch literally named
    # "refs/heads/main" conflates with "main" — inherent: the wire form
    # cannot carry that distinction.
    v = trim_identity(v)
    while v.startswith("refs/heads/"):
        # Re-strip after each removal: "refs/heads/ main" must reach the
        # same fixed point as " main", or stored and read-back diverge.
        v = trim_identity(v.removeprefix("refs/heads/"))
    return v


BranchName = Annotated[ScalarIdentity, AfterValidator(_branch_name)]


def _model_name(v: str) -> str:
    v = trim_identity(v)
    if not v:
        raise ValueError("model must be non-empty when present")
    return v


# model is the grouping key for every model-comparison surface: DPO pair
# buckets (org, model, prompt), A/B arms, significance, the per-model
# reports. Stripped and non-empty so padding cannot split an arm;
# provider-prefix spelling ("deepseek/x" vs "x") stays distinct: the gateway
# stamps whatever LiteLLM's SLO carries, and normalizing prefixes would
# fabricate identity across genuinely different routes.
ModelName = Annotated[ScalarIdentity, AfterValidator(_model_name)]


# Workflow names are descriptive. A path identifies a workflow definition;
# both preserve the existing stripped-empty sentinel where accepted.
WorkflowName = Annotated[str, AfterValidator(trim_identity)]
WorkflowPath = Annotated[ScalarIdentity, AfterValidator(trim_identity)]


# A fact's join key is never an abbreviation: attribution, rollouts,
# recovery, reward, and RLVR export all key on commit_sha, and `abc1234`
# would never join `abc1234def…`. 40 = SHA-1, 64 = SHA-256 object names —
# both full-length forms every forge and CI system sends in practice.
# Normalized (stripped, lowercased) because dedup lives in the database:
# uq_ci_run and uq_pushes_natural key on these columns and PostgreSQL compares
# TEXT byte-exact, so two spellings of one commit must not occupy two index
# entries. notes.py keeps its wider _HEX_OBJECT read guard — validating a
# value on its way to a git command line is a different job from validating
# a fact.
CommitSha = Annotated[str, AfterValidator(normalize_commit_sha)]


def _utc_representable(value: datetime) -> datetime:
    try:
        value.astimezone(UTC)
    except OverflowError:
        raise ValueError("timestamp must be representable in UTC") from None
    return value


# An aware instant that also converts to UTC. Offsets let year 9999 or year 1
# leave the UTC range: PostgreSQL stores the value, and every later read fails.
UtcRepresentableDatetime = Annotated[AwareDatetime, AfterValidator(_utc_representable)]


class GatewayProvider(StrEnum):
    LITELLM = "litellm"
    # Envelope-valid but unregistered in capture's ADAPTERS: the ingest
    # route 400s these until an adapter lands. UNKNOWN included — it is
    # part of the ingest contract (a clean 400, not a 422 schema error).
    PORTKEY = "portkey"
    HELICONE = "helicone"
    UNKNOWN = "unknown"


class CIProvider(StrEnum):
    # Grows as integrations exercise the vendor-neutral ingest: the caller
    # declares its normalized CI system, and the bearer token authenticates
    # that caller rather than attesting the provider assertion. OTHER is the
    # catch-all for systems not yet enumerated — never per-vendor parsing
    # server-side.
    GITHUB_ACTIONS = "github_actions"
    JENKINS = "jenkins"
    GITLAB_CI = "gitlab_ci"
    CIRCLECI = "circleci"
    BUILDKITE = "buildkite"
    OTHER = "other"


class CIResult(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    NEUTRAL = "neutral"
    UNKNOWN = "unknown"


class ForgeProvider(StrEnum):
    GITHUB = "github"


class AgentHarness(StrEnum):
    CLAUDE_CODE = "claude-code"
    COPILOT = "copilot"
    CODEX = "codex"
    CURSOR = "cursor"
    PI = "pi"


class InteractionMode(StrEnum):
    AGENT = "agent"
    INLINE = "inline"


class FactTable(StrEnum):
    """The quarantinable fact tables. Sessions are upserted metadata, not
    quarantinable facts, so they are deliberately absent."""

    INFERENCE_CALLS = "inference_calls"
    DEVELOPER_DECISIONS = "developer_decisions"
    CI_OUTCOMES = "ci_outcomes"
    PUSHES = "pushes"
    PULL_REQUEST_MERGES = "pull_request_merges"
    PULL_REQUEST_REVISIONS = "pull_request_revisions"
    EDIT_OBSERVATIONS = "edit_observations"
    REJECTED_EDITS = "rejected_edits"
    RETRY_LINKAGES = "retry_linkages"
    SESSION_COMMIT_OBSERVATIONS = "session_commit_observations"
    REPOSITORY_RENAMES = "repository_renames"
    COMPUTE_ALLOCATIONS = "compute_allocations"


class PushCommitCoverage(StrEnum):
    """How much of a push its captured commit list names."""

    COMPLETE = "complete"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


class ComputeAllocationSource(StrEnum):
    """Who chose a Compute allocation. Only ``randomized`` assignment supports
    a causal comparison between allocations; every other source is
    observational evidence."""

    # The environment's standing size; nobody asked for it.
    DEFAULT = "default"
    # The platform granted it because the coding agent asked for it.
    AGENT_REQUEST = "agent_request"
    # A person or a fixed operator rule chose it.
    OPERATOR = "operator"
    # An experiment assigned it at random, whether or not an agent asked.
    RANDOMIZED = "randomized"


class QuarantineAction(StrEnum):
    QUARANTINE = "quarantine"
    RELEASE = "release"


class AttestationSource(StrEnum):
    """Authority the receiving API verified, independent of payload metadata."""

    CLIENT = "client_self_asserted"
    GATEWAY = "gateway"
    CI = "ci_integration"
    PLATFORM = "platform"
    FORGE = "forge_hmac"


class TransformationOperation(StrEnum):
    REDACTED = "redacted"
    REPLACED = "replaced"
    NULLED = "nulled"


class TransformationReason(StrEnum):
    """Closed vocabulary for changes to captured content before storage."""

    STRUCTURED_CREDENTIAL = "structured_credential"
    AUTHORIZATION_HEADER = "authorization_header"
    API_KEY_ASSIGNMENT = "api_key_assignment"
    BEARER_TOKEN = "bearer_token"
    PROVIDER_KEY = "provider_key"
    URL_CREDENTIALS = "url_credentials"
    NUL_CODE_POINT = "nul_code_point"
    UNPAIRED_SURROGATE = "unpaired_surrogate"
    NON_FINITE_NUMBER = "non_finite_number"
    NUMBER_OUT_OF_RANGE = "number_out_of_range"


class IngestTransformation(BaseModel):
    """One audited kind of change to one captured location (ADR 0032).

    ``location`` names Fact fields and array positions. It stops at captured
    objects, because their keys are content too. No field echoes the original.
    """

    model_config = ConfigDict(frozen=True)

    location: str = Field(pattern=r"^(/[a-z_]+|/[0-9]+)+$")
    operation: TransformationOperation
    reason: TransformationReason
    count: int = Field(ge=1, le=2**63 - 1, strict=True)


class TextPart(BaseModel):
    """Plain text in a structured inference message."""

    type: Literal["text"] = "text"
    content: str


class ReasoningPart(BaseModel):
    """Readable model reasoning in a structured inference message."""

    type: Literal["reasoning"] = "reasoning"
    content: str


class ToolCallPart(BaseModel):
    """A model-requested tool invocation.

    The shape follows the OpenTelemetry Generative AI message schema. The
    tool-call id is distinct from the provider's model-call id.
    """

    type: Literal["tool_call"] = "tool_call"
    id: NonEmptyId
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolCallResponsePart(BaseModel):
    """A result supplied for an earlier tool call."""

    type: Literal["tool_call_response"] = "tool_call_response"
    id: NonEmptyId
    result: Any


InferenceMessagePart = Annotated[
    TextPart | ReasoningPart | ToolCallPart | ToolCallResponsePart,
    Field(discriminator="type"),
]


class InferenceMessage(BaseModel):
    """One ordered message in an inference request or response."""

    role: str
    parts: list[InferenceMessagePart]
    finish_reason: str | None = None


class InferenceCall(BaseModel):
    """Normalized model request and response fact.

    The canonical schema preserves the provider's ordered message parts.
    """

    schema_version: Literal[1] = 1
    inference_call_id: NonEmptyId = Field(default_factory=_uuid)
    org_id: OrgId
    session_id: NonEmptyId
    user_id: NonEmptyId | None = None
    gateway_provider: GatewayProvider
    model_provider: ScalarIdentity | None = None
    model: ModelName | None = None
    input_messages: list[InferenceMessage]
    output_messages: list[InferenceMessage]
    input_tokens: int | None = Field(default=None, ge=0, le=2**63 - 1)
    output_tokens: int | None = Field(default=None, ge=0, le=2**63 - 1)
    duration_ms: int | None = Field(default=None, ge=0, le=2**63 - 1)
    model_call_id: NonEmptyId | None = None
    # The gateway's clock when it observed the call. It orders calls and bounds
    # cohorts; it never says when Sediment could first read the Fact.
    observed_at: UtcRepresentableDatetime = Field(default_factory=_now)
    # Provider completion time. None when the source doesn't report one.
    occurred_at: UtcRepresentableDatetime | None = None
    captured_at: UtcRepresentableDatetime = Field(default_factory=_now)
    raw: dict[str, Any] = Field(default_factory=dict)
    ingest_transformations: list[IngestTransformation] = Field(default_factory=list)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _require_schema_version_one(cls, value: Any) -> int:
        if type(value) is not int or value != 1:
            raise ValueError("schema_version must be the integer 1")
        return value


class DeveloperDecision(BaseModel):
    """A developer's accept/reject of an AI-generated change. Session-scoped.

    ``occurred_at`` is required client-observed time, mapped from the OTLP
    record's timeUnixNano. No backfilling from server ingest time. Most decision
    dedup keys include it; native Cursor Write identity uses a deterministic
    ``decision_id`` while ``occurred_at`` preserves hook receipt time.
    """

    decision_id: NonEmptyId = Field(default_factory=_uuid)
    org_id: OrgId
    session_id: NonEmptyId
    user_id: NonEmptyId | None = None
    agent_harness: AgentHarness
    file_path: ScalarIdentity  # "" when the client emits no path (e.g. rejects)
    accepted: bool
    explicit: bool  # True = real human gesture; False = auto-applied/inferred
    interaction_mode: InteractionMode
    commit_sha: CommitSha | None = None
    # Per-call id joining back to the completion — NonEmptyId when present,
    # matching EditObservation.call_id (both read the same wire attribute; a
    # padded value must not strip on one fact and not the other, or the
    # edit-retention join silently never fires).
    call_id: NonEmptyId | None = None
    # Graded preference strength, currently Copilot-only: the four-gram
    # overlap between applied edit text and a later file observation, in
    # [0, 1] — enforced at the schema (nan/inf fail the bounds too), since
    # this value feeds reward policy as preference strength. Nullable —
    # every other harness (and older Copilot events without this data)
    # leaves it None; `accepted` remains the boolean flattening.
    edit_retention_score: float | None = Field(default=None, ge=0.0, le=1.0)
    # The delay bucket (ms) the vendor rate was measured at (Copilot buckets:
    # 0/5s/30s/2m/5m). The Copilot translator only sets it alongside a
    # edit_retention_score (the model does not enforce that pairing).
    observation_delay_ms: int | None = Field(default=None, ge=0, le=2**63 - 1)
    # AwareDatetime: occurred_at is a dedup-index component and _iso would
    # reinterpret a naive value in the host's local zone — a naive and an
    # aware spelling of one instant must not fail to collapse (store.py
    # already rejects naive read bounds for the same reason).
    occurred_at: UtcRepresentableDatetime
    captured_at: UtcRepresentableDatetime = Field(default_factory=_now)
    raw: dict[str, Any] = Field(default_factory=dict)
    ingest_transformations: list[IngestTransformation] = Field(default_factory=list)


class EditObservation(BaseModel):
    """The applied text and later observed file text for one AI edit, observed at
    session end by the client-side transcript extractor (ADR 0007).
    Session-scoped.

    The pair is the fact; the edit retention score is a derivation over it (the
    scorer seam in ``sediment_derive.survival``) —
    never computed client-side, so the metric stays a re-derivable policy
    choice. ``call_id`` is the tool-call id (Claude Code ``tool_use_id``,
    Codex ``call_id``) joining this pair to its ``DeveloperDecision``. A
    multi-file Codex patch keeps that parent id on every member and
    distinguishes files by ``file_path`` — the same fan-out shape decisions
    already use. A Claude Code MultiEdit keeps that parent id on every
    ``edits[]`` member under one ``file_path`` and distinguishes members by
    ``edit_part_index``. NotebookEdit keeps the parent id with
    ``file_path`` set to ``notebook_path`` (one cell per call).
    ``applied_text`` is the tool's written snippet: Edit/MultiEdit
    ``new_string``, Write ``content``, or NotebookEdit cell ``new_source``.
    ``observed_file_text`` is the file's content at session end, or the
    addressed notebook cell's source for NotebookEdit; ``""`` means the
    file or cell was gone.
    """

    observation_id: NonEmptyId = Field(default_factory=_uuid)
    org_id: OrgId
    session_id: NonEmptyId
    user_id: NonEmptyId | None = None
    agent_harness: AgentHarness
    file_path: (
        ScalarIdentity  # non-empty in practice: the translator skips path-less records
    )
    call_id: NonEmptyId
    applied_text: str  # the edit tool's new_string / Write content, as applied
    observed_file_text: str  # file content at session end ("" = file deleted)
    # Zero-based index into a MultiEdit ``edits[]`` list. Null for every
    # other edit tool (Edit, Write, NotebookEdit, Codex, pi). Same-file
    # MultiEdit parts share ``call_id`` and ``file_path``, so the index is
    # the remaining discriminator in the natural key — never a synthetic
    # child call id.
    edit_part_index: int | None = Field(default=None, ge=0, le=2**63 - 1, strict=True)
    # Lines changed by something other than the agent between this edit and
    # the next observation of the file. "External", not "human": a
    # formatter, a linter, a file watcher, or a rebase moves lines too, and
    # calling that a human correction at capture time would freeze a
    # judgment into a fact. Whether it graded as a correction is a policy
    # question for the derivation. Both are None when no window covered the
    # call — absent, never a zero that reads as "nobody touched it".
    # Bounded 0..int64 like CIOutcome.pr_number: an unbounded count
    # from a buggy or hostile sender passes Pydantic and then raises
    # OverflowError at INSERT, turning one bad attribute into a 500 on an
    # authenticated ingest route. strict=True for the same reason it is there
    # — a float or a bool must not coerce into a line count.
    external_lines_added: int | None = Field(
        default=None, ge=0, le=2**63 - 1, strict=True
    )
    external_lines_removed: int | None = Field(
        default=None, ge=0, le=2**63 - 1, strict=True
    )
    occurred_at: UtcRepresentableDatetime  # transcript timestamp; dedup key uses coalesce(edit_part_index, -1) — see uq_edit_observations_call
    captured_at: UtcRepresentableDatetime = Field(default_factory=_now)
    raw: dict[str, Any] = Field(default_factory=dict)
    ingest_transformations: list[IngestTransformation] = Field(default_factory=list)


class RejectedEdit(BaseModel):
    """The text a developer refused, for one rejected AI edit (ADR 0007).
    Session-scoped.

    A DPO pair needs the rejected sample's text, and for a non-gateway
    harness it exists nowhere else: the ``DeveloperDecision`` for a reject
    carries ``file_path=""`` and no content, and the gateway stores an
    empty completion for exactly the tool-call turns proposed edits live
    in. The client recovers the proposal from the transcript.

    Refusals only. A call the *tool* failed on is not captured: nobody
    judged that text, so it carries no preference signal. ``call_id`` (the
    tool-call id) joins this to the rejecting ``DeveloperDecision``, which
    is what makes it usable as a rejected side.

    There is deliberately no ``observed_file_text``: a refused edit never
    reached the file, so there is no file state to observe.
    """

    rejection_id: NonEmptyId = Field(default_factory=_uuid)
    org_id: OrgId
    session_id: NonEmptyId
    user_id: NonEmptyId | None = None
    agent_harness: AgentHarness
    file_path: (
        ScalarIdentity  # non-empty in practice: the translator skips path-less records
    )
    call_id: NonEmptyId
    proposed: str  # the denied new_string / Write content, as the model wrote it
    occurred_at: (
        UtcRepresentableDatetime  # the call's transcript timestamp (dedup key is
    )
    # (org, agent_harness, session, call_id) — see uq_rejected_edits_call)
    captured_at: UtcRepresentableDatetime = Field(default_factory=_now)
    raw: dict[str, Any] = Field(default_factory=dict)
    ingest_transformations: list[IngestTransformation] = Field(default_factory=list)


class RetryLinkage(BaseModel):
    """One rejected edit call and the accepted retry that followed it.

    The SessionEnd extractor emits this session-scoped fact only when a
    developer correction separates same-tool calls on the same file. The fact
    carries identifiers and audit metadata, never the correction or attempt
    text. Training-objective eligibility remains a derivation decision.
    """

    retry_linkage_id: NonEmptyId = Field(default_factory=_uuid)
    org_id: OrgId
    session_id: NonEmptyId
    user_id: NonEmptyId | None = None
    agent_harness: AgentHarness
    file_path: ScalarIdentity
    tool_name: Literal["Edit", "Write"]
    rejected_call_id: NonEmptyId
    accepted_call_id: NonEmptyId
    occurred_at: UtcRepresentableDatetime
    captured_at: UtcRepresentableDatetime = Field(default_factory=_now)
    raw: dict[str, Any] = Field(default_factory=dict)
    ingest_transformations: list[IngestTransformation] = Field(default_factory=list)

    @field_validator("file_path")
    @classmethod
    def _require_file_path(cls, value: str) -> str:
        value = trim_identity(value)
        if not value:
            raise ValueError("retry linkage file path must be non-empty")
        return value

    @model_validator(mode="after")
    def _require_distinct_calls(self) -> RetryLinkage:
        if self.rejected_call_id == self.accepted_call_id:
            raise ValueError("rejected and accepted call ids must differ")
        return self


class ComputeAllocation(BaseModel):
    """The CPU and memory limits one Session's execution environment received.
    Session-scoped.

    The execution platform that runs the coding agent sends this Fact when an
    allocation takes effect: once when the environment starts, and again on
    every resize. ``allocation_source`` records who chose it, so a later
    Derivation never mistakes an agent's own request for an assigned
    treatment. The Fact states the limits, not usage, and it carries no
    claim that the allocation changed completion time.

    ``occurred_at`` is the sender's clock. Derivations order a Session's
    allocations by it, then by ``allocation_seq`` when resizes share an instant,
    and never compare it with gateway-observed times.
    Units are lossless integers: millicores (1000 = one CPU) and bytes. An
    absent value is unknown, never zero; at least one is present.
    """

    allocation_id: NonEmptyId = Field(default_factory=_uuid)
    org_id: OrgId
    session_id: NonEmptyId
    allocation_source: ComputeAllocationSource
    # strict=True and int64-bounded like the other counts: a float or a bool
    # must not coerce into a limit, and an overflow must 422, not 500.
    cpu_millicores: int | None = Field(default=None, ge=1, le=2**63 - 1, strict=True)
    memory_bytes: int | None = Field(default=None, ge=1, le=2**63 - 1, strict=True)
    # Dedup-index component: aware like DeveloperDecision.occurred_at, and
    # UTC-representable so a stored allocation can always be read back.
    occurred_at: UtcRepresentableDatetime
    # The sender's own resize counter. None when the platform has none.
    allocation_seq: int | None = Field(default=None, ge=0, le=2**63 - 1, strict=True)
    # The store replaces this with the source that the API verified. An offline
    # writer that says nothing gets the weakest claim.
    attestation: AttestationSource = AttestationSource.CLIENT
    captured_at: UtcRepresentableDatetime = Field(default_factory=_now)

    @model_validator(mode="after")
    def _require_limit(self) -> ComputeAllocation:
        if self.cpu_millicores is None and self.memory_bytes is None:
            raise ValueError(
                "compute allocation requires cpu_millicores or memory_bytes"
            )
        return self


class _RepositoryFact(BaseModel):
    """Captured canonical repository identity on repository-scoped Facts."""

    schema_version: Literal[2] = 2
    repository_provider: ForgeProvider
    repository_host: ForgeHost
    repository_id: ProviderRepositoryId

    @field_validator("schema_version", mode="before")
    @classmethod
    def _require_repository_schema_version(cls, value: Any) -> int:
        if type(value) is not int or value != 2:
            raise ValueError("schema_version must be the integer 2")
        return value

    @model_validator(mode="after")
    def _require_repository_provider_agreement(self):
        provider = getattr(self, "provider", None)
        if not isinstance(provider, ForgeProvider):
            return self
        if self.repository_provider != provider:
            raise ValueError("repository provider must match the forge provider")
        head_provider = getattr(self, "head_repository_provider", None)
        if head_provider is not None and head_provider != provider:
            raise ValueError("repository provider must match the forge provider")
        return self


class CIOutcome(_RepositoryFact):
    """One provider-observed terminal CI pipeline run attempt.

    Repo-scoped, not session-scoped. The fact preserves provider evidence;
    derivations decide whether that evidence can label training data.
    """

    outcome_id: NonEmptyId = Field(default_factory=_uuid)
    org_id: OrgId
    provider: CIProvider
    # Provider-issued pipeline-run identity. Every capture door must supply it;
    # URL is only a location and retries can reuse it. The value must be unique
    # within the deployment organization and one CI instance.
    run_id: NonEmptyId
    # Host of the CI system, which can differ from the Git forge. None when the
    # sender doesn't name it.
    ci_instance_host: ForgeHost | None = None
    # None means the provider didn't report an attempt. The UNIQUE index treats
    # absent attempts of one run as equal.
    run_attempt: int | None = Field(default=None, ge=1, le=2**63 - 1, strict=True)
    # Forge-relative "owner/repo". None means the forge didn't report a name.
    repo: RequiredRepoSlug | None
    commit_sha: CommitSha
    branch: BranchName
    result: CIResult
    workflow_name: WorkflowName = ""  # workflow_run.name, e.g. "CI"
    workflow_id: NonEmptyId | None = None
    # workflow_run.path: the check's YAML inside the repo — the mirror holds
    # that file at every commit, so definition + repo state are in-perimeter.
    # Stripped; empty degrades to None at the parsers (absent, never
    # guessed) — "" would fragment the lineage key vs a genuine None.
    workflow_path: WorkflowPath | None = None
    # Provider location for the run. It is display and navigation metadata,
    # never identity or a dedup component.
    run_url: NonEmptyContent | None = None
    # Exact provider terminal value before normalization. Unknown values stay
    # here even when ``result`` becomes UNKNOWN.
    provider_result: NonEmptyContent | None = None
    # Structured provider evidence only. Capture never derives either value
    # from free-form CI logs.
    error_type: NonEmptyContent | None = None
    reason: CIReason | None = None
    # Source contract provenance. Absence stays None; translators don't
    # invent a specification version or delivery id.
    source_event_type: NonEmptyContent | None = None
    source_spec_version: NonEmptyContent | None = None
    source_event_id: NonEmptyId | None = None
    # Every pull request the provider associates with the run, in ascending
    # order. Empty means that the provider named none.
    pr_numbers: Annotated[
        list[Annotated[int, Field(ge=1, le=2**63 - 1, strict=True)]],
        AfterValidator(lambda numbers: sorted(set(numbers))),
    ] = Field(default_factory=list)
    attestation: AttestationSource = AttestationSource.CLIENT
    # Source event time. None when the source doesn't document one.
    occurred_at: UtcRepresentableDatetime | None = None
    captured_at: UtcRepresentableDatetime = Field(default_factory=_now)
    raw: dict[str, Any] = Field(default_factory=dict)
    ingest_transformations: list[IngestTransformation] = Field(default_factory=list)


class Push(_RepositoryFact):
    """A forge push receipt: derivation trigger and audit fact. Git truth
    lives in the mirror, not here."""

    push_id: NonEmptyId = Field(default_factory=_uuid)
    org_id: OrgId
    provider: ForgeProvider
    repo: RequiredRepoSlug | None  # None = absent (push_missing_repo trail)
    clone_url: str
    # NonEmptyId: uq_pushes_natural component — the door gates the
    # refs/heads/ shape; the schema pins non-empty like every dedup key.
    ref: NonEmptyId  # e.g. "refs/heads/main"
    # Push carries no `raw`, so normalizing case here discards the original
    # spelling — theoretical, GitHub always sends lowercase.
    before_sha: CommitSha | None  # None = the push created the branch
    after_sha: CommitSha
    forced: bool = False
    # Commits that the forge listed, in its order. A list that isn't `complete`
    # never proves that an unlisted commit is outside the push.
    commit_shas: list[CommitSha] = Field(default_factory=list)
    commit_coverage: PushCommitCoverage = PushCommitCoverage.UNKNOWN
    declared_commit_count: int | None = Field(
        default=None, ge=0, le=2**63 - 1, strict=True
    )
    # Source event time. None when the source doesn't document one.
    occurred_at: UtcRepresentableDatetime | None = None
    captured_at: UtcRepresentableDatetime = Field(default_factory=_now)
    ingest_transformations: list[IngestTransformation] = Field(default_factory=list)

    @field_validator("before_sha")
    @classmethod
    def _require_a_real_commit(cls, value: str | None) -> str | None:
        if value is not None and not value.strip("0"):
            raise ValueError("branch creation has no before_sha; send None")
        return value

    @model_validator(mode="after")
    def _require_consistent_coverage(self) -> Push:
        listed, declared = len(self.commit_shas), self.declared_commit_count
        if declared is not None and listed > declared:
            raise ValueError("push lists more commits than it declares")
        if self.commit_coverage is PushCommitCoverage.COMPLETE and declared not in (
            None,
            listed,
        ):
            raise ValueError("complete push coverage requires every declared commit")
        if self.commit_coverage is PushCommitCoverage.PARTIAL and declared == listed:
            raise ValueError("partial push coverage requires a missing commit")
        return self


class SessionCommitObservation(_RepositoryFact):
    """The first time one source reports a Session-to-commit edge."""

    observation_id: NonEmptyId = Field(default_factory=_uuid)
    org_id: OrgId
    repo: RequiredRepoSlug
    commit_sha: CommitSha
    session_id: NonEmptyId
    attestation: AttestationSource = AttestationSource.CLIENT
    # Source event time. None when the source doesn't document one.
    occurred_at: UtcRepresentableDatetime | None = None
    captured_at: UtcRepresentableDatetime = Field(default_factory=_now)


class _PullRequestFact(_RepositoryFact):
    """One pull request's base and, unless its fork was deleted, its head."""

    @field_validator("head_ref", "base_ref", check_fields=False)
    @classmethod
    def _require_branches(cls, value: str) -> str:
        if not value:
            raise ValueError("pull request branches must be non-empty")
        return value

    @model_validator(mode="after")
    def _require_complete_head_repository(self):
        head = (
            self.head_repo,
            self.head_repository_provider,
            self.head_repository_host,
            self.head_repository_id,
        )
        if None in head and any(value is not None for value in head):
            raise ValueError("pull request head repository must be complete or absent")
        return self


class PullRequestMerge(_PullRequestFact):
    """Immutable pull request merge boundary captured from a forge."""

    merge_id: NonEmptyId = Field(default_factory=_uuid)
    org_id: OrgId
    provider: ForgeProvider
    repo: RequiredRepoSlug
    pr_number: int = Field(ge=1, le=2**63 - 1, strict=True)
    # All four are None when the forge reports a deleted contributor fork.
    head_repo: RequiredRepoSlug | None
    head_repository_provider: ForgeProvider | None
    head_repository_host: ForgeHost | None
    head_repository_id: ProviderRepositoryId | None
    head_ref: BranchName
    head_sha: CommitSha
    base_ref: BranchName
    base_sha: CommitSha
    merge_commit_sha: CommitSha
    merged_at: UtcRepresentableDatetime
    source_event_id: NonEmptyId | None = None
    # Source event time. None when the source doesn't document one.
    occurred_at: UtcRepresentableDatetime | None = None
    captured_at: UtcRepresentableDatetime = Field(default_factory=_now)


class PullRequestRevision(_PullRequestFact):
    """Immutable pull request head revision observed at a forge boundary."""

    revision_id: NonEmptyId = Field(default_factory=_uuid)
    org_id: OrgId
    provider: ForgeProvider
    repo: RequiredRepoSlug
    pr_number: int = Field(ge=1, le=2**63 - 1, strict=True)
    # All four are None when the forge reports a deleted contributor fork.
    head_repo: RequiredRepoSlug | None
    head_repository_provider: ForgeProvider | None
    head_repository_host: ForgeHost | None
    head_repository_id: ProviderRepositoryId | None
    head_ref: BranchName
    head_sha: CommitSha
    base_ref: BranchName
    base_sha: CommitSha
    previous_head_sha: CommitSha | None = None
    source_event_id: NonEmptyId | None = None
    # Source event time. None when the source doesn't document one.
    occurred_at: UtcRepresentableDatetime | None = None
    captured_at: UtcRepresentableDatetime = Field(default_factory=_now)


class RepositoryRename(BaseModel):
    """A provider-observed name change for one identified repository."""

    schema_version: Literal[1] = 1
    rename_id: NonEmptyId = Field(default_factory=_uuid)
    org_id: OrgId
    repository_provider: ForgeProvider
    repository_host: ForgeHost
    repository_id: ProviderRepositoryId
    old_repo: RequiredRepoSlug
    new_repo: RequiredRepoSlug
    source_event_id: NonEmptyId | None = None
    occurred_at: UtcRepresentableDatetime | None = None
    captured_at: UtcRepresentableDatetime = Field(default_factory=_now)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _require_schema_version_one(cls, value: Any) -> int:
        if type(value) is not int or value != 1:
            raise ValueError("schema_version must be the integer 1")
        return value

    @model_validator(mode="after")
    def _require_distinct_names(self):
        if self.old_repo == self.new_repo:
            raise ValueError("repository rename requires distinct names")
        return self


class QuarantineRecord(BaseModel):
    """One row of the append-only quarantine log (ADR 0001): a fact about a
    fact's exclusion from derivations. A fact is quarantined iff its most
    recent record (by append order) has ``action='quarantine'``.
    ``recorded_at`` is audit metadata, not the ordering key — it is stamped
    at append time and a wall-clock step must not flip latest-wins. Facts
    are never deleted; they are quarantined.
    """

    quarantine_id: NonEmptyId = Field(default_factory=_uuid)
    org_id: OrgId
    fact_table: FactTable
    # NonEmptyId: ghost ids are documented-legal (see quarantine_fact),
    # but an empty/whitespace id is a typo that quarantines nothing.
    fact_id: NonEmptyId
    action: QuarantineAction
    reason: str  # free text, required — audit trail
    recorded_at: UtcRepresentableDatetime = Field(default_factory=_now)

    @field_validator("reason")
    @classmethod
    def _reason_required(cls, v: str) -> str:
        # An exclusion without a recorded reason is how audit trails die. An
        # operator can retype a reason, so nothing here is replaced silently.
        if not v.strip():
            raise ValueError("reason is required")
        return _scalar_identity(v)
