# SPDX-License-Identifier: AGPL-3.0-or-later
"""Runtime configuration via environment variables (``SEDIMENT_`` prefix, .env)."""

import json
import re
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    TypeAdapter,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sediment_core import ForgeHost, NonEmptyId, normalize_org_id
from sediment_core.evidence import CONTEXT_DISCOVERY_SESSION_LIMIT

# Token values that mean "operator never configured a real secret".
_INSECURE_DEFAULTS = {
    "",
    "changeme",
    "change-me",
    "replace-me",
    "your-token",
    "your-secret",
    "password",
    "secret",
}
_CLIENT_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
# ADR 0018: production rejects a hand-edited operator, ingest, or webhook
# secret shorter than this floor. scripts/create_deploy_env.py generates
# 64-character secrets; 24 stays well under that while still costing an
# unthrottled online guesser (see docs/adr/0018) meaningfully more than a
# short word does.
_MIN_SECRET_LENGTH = 24
_FORGE_HOST = TypeAdapter(ForgeHost)
_RETRIEVAL_GRANT_BYTES_LIMIT = 16 * 1024


_RETRIEVAL_SESSION_IDS_ADAPTER: TypeAdapter[list[NonEmptyId]] = TypeAdapter(
    list[NonEmptyId]
)


IngestScope = Literal["ingest:client", "ingest:gateway", "ingest:ci", "ingest:compute"]


class IngestCredential(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    scope: IngestScope
    token: SecretStr

    @field_validator("token")
    @classmethod
    def _token(cls, token: SecretStr) -> SecretStr:
        value = token.get_secret_value().strip()
        if not value or any(not 33 <= ord(c) <= 126 for c in value):
            raise ValueError("invalid ingest credential")
        return SecretStr(value)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="SEDIMENT_",
        extra="ignore",
        hide_input_in_errors=True,
    )

    # Tenancy: the org every fact is stamped with. Required — no
    # default — and normalized at construction, so a missing or invalid
    # SEDIMENT_ORG_ID fails the boot and two case-variant configs converge
    # on the same tenant.
    org_id: str

    # PostgreSQL is the sole active fact store. SecretStr prevents settings
    # representations and validation diagnostics from echoing credentials.
    database_url: SecretStr
    # Cap each setting below a common PostgreSQL max_connections default so a
    # single process cannot request an absurd pool. Deployment totals still need
    # replicas × workers × 2 × (pool + overflow) headroom.
    api_pool_size: int = Field(default=5, ge=1, le=100)
    api_max_overflow: int = Field(default=5, ge=0, le=100)
    # Operator-named database roles (ADR 0027); empty means the default name.
    # The lifespan validates them, keeping postgres_roles out of workers.
    migrator_role: str = ""
    runtime_role: str = ""
    operator_role: str = ""

    # Raw git substrate: base dir for the per-(org, repo) bare mirrors.
    # None (unset) disables mirror refresh entirely — facts still flow;
    # the mirror is best-effort substrate (ADR 0001).
    mirror_path: str | None = None
    # Clone-host allowlist for the mirror's clone_url confinement, JSON in
    # the env (SEDIMENT_ALLOWED_CLONE_HOSTS='["github.com"]'). Empty = any
    # public host. An explicit entry trusts that host, including private
    # addresses; production still refuses file: URLs.
    allowed_clone_hosts: list[str] = []

    # Auth
    api_bearer_token: str = Field(default="", repr=False)
    operator_token: SecretStr = SecretStr("")
    retrieval_token: SecretStr | None = None
    retrieval_session_id: NonEmptyId | None = None
    retrieval_session_ids: Annotated[list[NonEmptyId] | None, NoDecode] = None
    ingest_tokens: Annotated[dict[str, IngestCredential], NoDecode] = Field(
        default_factory=dict
    )
    github_webhook_secret: str = Field(default="changeme", repr=False)

    # Trusted provider namespace, never derived from webhook headers or URLs.
    github_host: ForgeHost = "github.com"
    github_webhook_secrets: Annotated[dict[ForgeHost, SecretStr], NoDecode] = Field(
        default_factory=dict, repr=False
    )

    @field_validator("github_webhook_secrets", mode="before")
    @classmethod
    def _parse_forge_secrets(cls, value):
        def bindings(pairs):
            result = {}
            for name, secret in pairs:
                host = _FORGE_HOST.validate_python(name)
                if host in result:
                    raise ValueError("duplicate GitHub host")
                result[host] = secret
            return result

        if isinstance(value, str):
            value = json.loads(value, object_pairs_hook=bindings)
        if not isinstance(value, dict):
            raise ValueError("expected GitHub hosts mapped to webhook secrets")
        return bindings(value.items())

    @field_validator("github_webhook_secrets")
    @classmethod
    def _validate_forge_secrets(cls, value):
        for secret in value.values():
            token = secret.get_secret_value()
            if len(token) < _MIN_SECRET_LENGTH or any(
                not 33 <= ord(c) <= 126 for c in token
            ):
                raise ValueError("invalid GitHub webhook secret")
        return value

    # Fail-closed escape hatch. False (the production default) means
    # validate_production_security() enforces real secrets; set
    # SEDIMENT_DEV_MODE=true ONLY for local dev, where the "changeme"
    # defaults are intentionally tolerated.
    dev_mode: bool = False

    enable_docs: bool = True

    @field_validator("org_id")
    @classmethod
    def _canonical_org(cls, v: str) -> str:
        return normalize_org_id(v)

    @field_validator("database_url")
    @classmethod
    def _strip_database_url(cls, v: SecretStr) -> SecretStr:
        # A mounted/piped secret often arrives with a trailing newline (see
        # _strip_secret); rstrip only \r/\n so a percent-encoded space in the
        # password survives. Reject empty-after-trim so the boot fails fast
        # at construction with a named-setting message instead of after a
        # ~30 s retry in lifespan against a newline-corrupted target.
        cleaned = v.get_secret_value().rstrip("\r\n")
        if not cleaned:
            raise ValueError(
                "database_url is unset or empty; set SEDIMENT_DATABASE_URL "
                "to a migrated PostgreSQL database."
            )
        return SecretStr(cleaned)

    @field_validator("api_bearer_token", "github_webhook_secret")
    @classmethod
    def _strip_secret(cls, v: str) -> str:
        # A mounted/piped secret often arrives with a trailing newline;
        # stored verbatim it can never match what a client sends, and a
        # whitespace-only value would sail past the insecure-default check.
        return v.strip()

    @field_validator("operator_token")
    @classmethod
    def _strip_operator_token(cls, value: SecretStr) -> SecretStr:
        return SecretStr(value.get_secret_value().strip())

    @field_validator("retrieval_token")
    @classmethod
    def _strip_retrieval_token(cls, value: SecretStr | None) -> SecretStr | None:
        return None if value is None else SecretStr(value.get_secret_value().strip())

    @field_validator("retrieval_session_ids", mode="before")
    @classmethod
    def _parse_retrieval_sessions(cls, value):
        if value is None:
            return None
        try:
            encoded = (
                value
                if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False)
            )
            if len(encoded.encode("utf-8")) > _RETRIEVAL_GRANT_BYTES_LIMIT:
                raise ValueError
            if isinstance(value, str):
                value = json.loads(value)
            if (
                not isinstance(value, list)
                or not 1 <= len(value) <= CONTEXT_DISCOVERY_SESSION_LIMIT
                or any(not isinstance(item, str) for item in value)
            ):
                raise ValueError
            normalized = _RETRIEVAL_SESSION_IDS_ADAPTER.validate_python(value)
            if len(set(normalized)) != len(normalized):
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            raise ValueError(
                "retrieval_session_ids must be a JSON array of 1–32 unique valid IDs within 16 KiB"
            ) from None
        return normalized

    @property
    def context_session_ids(self) -> tuple[NonEmptyId, ...]:
        """The deployment grant, with no first-member singleton default."""
        if self.retrieval_session_id is not None:
            return (self.retrieval_session_id,)
        return tuple(sorted(self.retrieval_session_ids or ()))

    @field_validator("ingest_tokens", mode="before")
    @classmethod
    def _parse_ingest_tokens(cls, value):
        def unique_pairs(pairs):
            result = {}
            for key, secret in pairs:
                if key in result:
                    raise ValueError(
                        "ingest_tokens contains duplicate client identifiers"
                    )
                result[key] = secret
            return result

        if isinstance(value, str):
            try:
                value = json.loads(value, object_pairs_hook=unique_pairs)
            except (ValueError, RecursionError):
                raise ValueError(
                    "ingest_tokens must be a JSON object with unique client identifiers"
                ) from None
        if not isinstance(value, dict):
            raise ValueError("ingest_tokens must map client identifiers to secrets")
        normalized = {}
        for client_id, secret in value.items():
            if (
                not isinstance(client_id, str)
                or not _CLIENT_ID.fullmatch(client_id)
                or client_id in {"operator", "legacy", "retrieval"}
            ):
                raise ValueError(
                    "ingest_tokens contains an invalid or reserved client identifier"
                )
            try:
                normalized[client_id] = IngestCredential.model_validate(secret)
            except ValueError:
                raise ValueError(
                    "each ingest credential requires exactly one scope and token"
                ) from None
        return normalized

    @model_validator(mode="after")
    def _distinct_credentials(self) -> "Settings":
        if self.github_host in self.github_webhook_secrets:
            raise ValueError("duplicate GitHub host")
        secrets = [
            self.operator_token.get_secret_value(),
            self.api_bearer_token,
            self.github_webhook_secret,
            *(key.get_secret_value() for key in self.github_webhook_secrets.values()),
            *(entry.token.get_secret_value() for entry in self.ingest_tokens.values()),
        ]
        active = [secret for secret in secrets if secret]
        if len(set(active)) != len(active):
            raise ValueError(
                "webhook, operator and ingest credentials must be distinct"
            )
        return self

    @model_validator(mode="after")
    def _validate_retrieval(self) -> "Settings":
        # Agent read authority never inherits development-mode exemptions.
        source_count = sum(
            source is not None
            for source in (self.retrieval_session_id, self.retrieval_session_ids)
        )
        if source_count != int(self.retrieval_token is not None):
            raise ValueError(
                "retrieval_token requires exactly one of retrieval_session_id or retrieval_session_ids"
            )
        if self.retrieval_token is None:
            return self
        token = self.retrieval_token.get_secret_value()
        if (
            token.lower() in _INSECURE_DEFAULTS
            or len(token) < _MIN_SECRET_LENGTH
            or any(not 33 <= ord(char) <= 126 for char in token)
        ):
            raise ValueError(
                "retrieval_token must be a strong printable ASCII secret of at least 24 characters"
            )
        other_secrets = {
            self.operator_token.get_secret_value(),
            self.api_bearer_token,
            self.github_webhook_secret,
            *(key.get_secret_value() for key in self.github_webhook_secrets.values()),
            *(entry.token.get_secret_value() for entry in self.ingest_tokens.values()),
        }
        if token in other_secrets:
            raise ValueError(
                "retrieval_token must differ from all other configured secrets"
            )
        return self

    def validate_production_security(self) -> list[str]:
        """Return human-readable security problems for a production boot.

        Pure: no I/O, no logging, never echoes a configured secret value. The
        caller (main.py) is responsible for raising. Returns ``[]`` when
        ``dev_mode`` is True (local dev opts out of the check).
        """
        if self.dev_mode:
            return []

        problems: list[str] = []
        operator = self.operator_token.get_secret_value()
        ingest = [
            entry.token.get_secret_value() for entry in self.ingest_tokens.values()
        ]
        if self.api_bearer_token:
            ingest.append(self.api_bearer_token)
        if (
            operator.lower() in _INSECURE_DEFAULTS
            or len(operator) < _MIN_SECRET_LENGTH
            or any(not 33 <= ord(c) <= 126 for c in operator)
        ):
            problems.append(
                "operator_token is unset, invalid, or shorter than "
                f"{_MIN_SECRET_LENGTH} characters; set SEDIMENT_OPERATOR_TOKEN to a "
                "strong secret."
            )
        if not ingest:
            problems.append(
                "ingest credentials are unset; set SEDIMENT_INGEST_TOKENS or the ingest-only api_bearer_token (SEDIMENT_API_BEARER_TOKEN)."
            )
        if any(
            secret.lower() in _INSECURE_DEFAULTS
            or len(secret) < _MIN_SECRET_LENGTH
            or any(not 33 <= ord(c) <= 126 for c in secret)
            for secret in ingest
        ):
            problems.append(
                "ingest_tokens or api_bearer_token contains an empty, invalid, or "
                f"shorter-than-{_MIN_SECRET_LENGTH}-character secret; configure real "
                "ingest credentials."
            )
        if (
            self.github_webhook_secret.lower() in _INSECURE_DEFAULTS
            or len(self.github_webhook_secret) < _MIN_SECRET_LENGTH
        ):
            problems.append(
                "github_webhook_secret is unset, invalid, or shorter than "
                f"{_MIN_SECRET_LENGTH} characters; set SEDIMENT_GITHUB_WEBHOOK_SECRET "
                "to a strong secret."
            )
        return problems

    def config_warnings(self) -> list[str]:
        """Advisory (non-fatal) posture warnings for a production boot. Pure:
        no I/O, no logging. main.py logs each at WARNING. Unlike
        validate_production_security(), these never block the boot."""
        warnings: list[str] = []
        # Mirror mode enforces clone-URL confinement outside dev mode, but an
        # empty allowlist still admits any *public* host a valid-signature
        # webhook names (internal/private hosts and file: URLs stay refused).
        # Surface the open posture at boot so an operator chose it knowingly.
        if not self.dev_mode and self.mirror_path and not self.allowed_clone_hosts:
            warnings.append(
                "SEDIMENT_MIRROR_PATH is set with an empty "
                "SEDIMENT_ALLOWED_CLONE_HOSTS: any public host a valid-signature "
                "webhook names will be fetched (internal/private hosts and file: "
                "URLs are still refused). Set SEDIMENT_ALLOWED_CLONE_HOSTS to your "
                'forge host(s) to close this, e.g. ["github.com"].'
            )
        return warnings


settings = Settings()
