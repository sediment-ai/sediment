# SPDX-License-Identifier: AGPL-3.0-or-later
"""Generate canonical JSON Schemas, their catalog, and the schema reference.

Structure comes from Pydantic's ``TypeAdapter(...).json_schema(mode="serialization")``
over the code-owned contract registry in ``sediment_export.schema_contracts``.
Human prose lives in ``scripts/schema_descriptions.json``; an unmapped field
fails the run so a new field cannot ship undocumented. CI runs ``--check`` and
``--compatibility-base``.
"""

from __future__ import annotations

import argparse
import dataclasses
import enum
import json
import re
import subprocess
import sys
import typing
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Never, get_args, get_origin

from pydantic import (
    BaseModel,
    PydanticSchemaGenerationError,
    TypeAdapter,
    WithJsonSchema,
)
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaValue
from pydantic_core import CoreSchema
from sediment_core.models import (
    AgentHarness,
    AttestationSource,
    CIProvider,
    CIResult,
    ComputeAllocationSource,
    DecisionVerdictKind,
    EditContextCoverage,
    EditOperation,
    FactTable,
    ForgeProvider,
    GatewayProvider,
    InteractionMode,
    PushCommitCoverage,
    QuarantineAction,
    TransformationOperation,
    TransformationReason,
    ToolCallPhase,
    VendorRetentionMetric,
)
from sediment_derive.attribution import AttributionSource
from sediment_derive.survival import EditFate
from sediment_export.price_manifest import PRICE_DECIMAL_PATTERN
from sediment_export.schema_contracts import (
    CONTRACT_GROUPS,
    CONTRACTS,
    SCHEMA_DIALECT,
    SchemaContract,
)

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from _doc_gen import (  # noqa: E402
    REPO_ROOT,
    markdown_table,
    sync_generated_files,
)

OUT_PATH = REPO_ROOT / "docs" / "reference" / "schema.md"
CATALOG_PATH = REPO_ROOT / "schemas" / "catalog.json"
DESCRIPTIONS_PATH = _SCRIPTS_DIR / "schema_descriptions.json"

GROUPS: list[tuple[str, str, list[tuple[type, str]]]] = [
    (
        title,
        description,
        [(contract.python_type_object, contract.purpose) for contract in contracts],
    )
    for title, description, contracts in CONTRACT_GROUPS
]


class _SchemaDescriptions(BaseModel):
    header: str
    enums: dict[str, str]
    common: dict[str, str]
    fields: dict[str, str]
    reference_fields: dict[str, str]
    reference_purposes: dict[str, str]


_DESCRIPTIONS = _SchemaDescriptions.model_validate_json(
    DESCRIPTIONS_PATH.read_text(encoding="utf-8")
)
ENUMS: list[tuple[type[enum.Enum], str]] = [
    (enum_cls, _DESCRIPTIONS.enums[enum_cls.__name__])
    for enum_cls in (
        GatewayProvider,
        AgentHarness,
        InteractionMode,
        DecisionVerdictKind,
        EditOperation,
        EditContextCoverage,
        VendorRetentionMetric,
        ToolCallPhase,
        CIProvider,
        CIResult,
        ForgeProvider,
        FactTable,
        ComputeAllocationSource,
        AttestationSource,
        PushCommitCoverage,
        TransformationOperation,
        TransformationReason,
        QuarantineAction,
        AttributionSource,
        EditFate,
    )
]
COMMON = _DESCRIPTIONS.common
FIELDS = _DESCRIPTIONS.fields
REFERENCE_FIELDS = _DESCRIPTIONS.reference_fields
REFERENCE_PURPOSES = _DESCRIPTIONS.reference_purposes
_HEADER = _DESCRIPTIONS.header

_EMPTY_LIST_TYPE = Annotated[
    list[object], WithJsonSchema({"type": "array", "items": False})
]
_NUMERIC_CONSTRAINTS = (
    "minimum",
    "exclusiveMinimum",
    "maximum",
    "exclusiveMaximum",
)


def _is_never_list(annotation: object) -> bool:
    return get_origin(annotation) is list and get_args(annotation) == (Never,)


def _adapter_type(cls: type) -> type:
    """Substitute ``list[Never]`` so Pydantic can compile a core schema."""
    if not dataclasses.is_dataclass(cls):
        return cls
    hints = typing.get_type_hints(cls, include_extras=True)
    if not any(_is_never_list(hint) for hint in hints.values()):
        return cls
    adapted_fields = [
        (
            field.name,
            _EMPTY_LIST_TYPE
            if _is_never_list(hints[field.name])
            else hints[field.name],
            dataclasses.field(metadata=dict(field.metadata)),
        )
        for field in dataclasses.fields(cls)
    ]
    return dataclasses.make_dataclass(cls.__name__, adapted_fields, frozen=True)


_CONTRACT_ADAPTERS: dict[type, TypeAdapter[object]] = {
    contract.python_type_object: TypeAdapter(_adapter_type(contract.python_type_object))
    for contract in CONTRACTS
}


def _describe(cls: type, name: str) -> str:
    key = f"{cls.__name__}.{name}"
    if key in FIELDS:
        return FIELDS[key]
    if name in COMMON:
        return COMMON[name]
    raise SystemExit(
        f"error: no description for {key} — add it to common (if the name "
        "means the same everywhere) or fields in scripts/schema_descriptions.json"
    )


def _reference_description(cls: type, name: str) -> str:
    """Clarify lookup prose without rewriting immutable schema annotations."""
    if name == "captured_at" and f"{cls.__name__}.{name}" not in FIELDS:
        return "When Sediment captured the Fact, stamped server-side."
    if description := REFERENCE_FIELDS.get(f"{cls.__name__}.{name}"):
        return description
    return _describe(cls, name)


def _wraps_decimal(schema: Mapping[str, object]) -> bool:
    current: object = schema
    while isinstance(current, Mapping):
        if current.get("type") == "decimal":
            return True
        current = current.get("schema")
    return False


def _without_null(prop: JsonSchemaValue) -> JsonSchemaValue:
    branches = prop.get("anyOf")
    if not isinstance(branches, list):
        return prop
    non_null = [branch for branch in branches if branch != {"type": "null"}]
    if len(non_null) == 1 and isinstance(non_null[0], dict):
        return dict(non_null[0])
    return {**prop, "anyOf": non_null}


class SedimentJsonSchema(GenerateJsonSchema):
    """Pydantic JSON Schema generator matching Sediment's canonical wire contracts."""

    def sort(
        self, value: JsonSchemaValue, parent_key: str | None = None
    ) -> JsonSchemaValue:
        return value

    def field_title_should_be_set(self, schema: CoreSchema) -> bool:
        return False

    def decimal_schema(self, schema: CoreSchema) -> JsonSchemaValue:
        return {
            "type": "string",
            "format": "decimal",
            "pattern": PRICE_DECIMAL_PATTERN,
        }

    def generate_inner(self, schema: CoreSchema) -> JsonSchemaValue:
        serialization = schema.get("serialization")
        if (
            _wraps_decimal(schema)
            and isinstance(serialization, Mapping)
            and serialization.get("return_schema") == {"type": "str"}
        ):
            return self.decimal_schema(schema)
        result = super().generate_inner(schema)
        metadata = schema.get("metadata")
        updates = (
            metadata.get("pydantic_js_updates")
            if isinstance(metadata, Mapping)
            else None
        )
        if isinstance(result, dict) and isinstance(updates, Mapping):
            for key, value in updates.items():
                result.setdefault(key, value)
        return result

    def literal_schema(self, schema: CoreSchema) -> JsonSchemaValue:
        result = super().literal_schema(schema)
        expected = schema.get("expected", ())
        if isinstance(expected, list) and any(
            isinstance(item, enum.Enum) for item in expected
        ):
            result.pop("type", None)
        return result

    def tagged_union_schema(self, schema: CoreSchema) -> JsonSchemaValue:
        choices = schema.get("choices", {})
        return {"anyOf": [self.generate_inner(choice) for choice in choices.values()]}

    def dict_schema(self, schema: CoreSchema) -> JsonSchemaValue:
        keys_schema = schema.get("keys_schema")
        values_schema = schema.get("values_schema")
        val_schema: JsonSchemaValue = (
            {} if values_schema is None else self.generate_inner(values_schema)
        )
        if isinstance(keys_schema, Mapping) and keys_schema.get("type") == "literal":
            return {
                "type": "object",
                "properties": dict.fromkeys(keys_schema["expected"], val_schema),
                "additionalProperties": False,
            }
        return {"type": "object", "additionalProperties": val_schema}

    def default_schema(self, schema: CoreSchema) -> JsonSchemaValue:
        return self.generate_inner(schema["schema"])

    def _enrich_object(
        self, cls: type, json_schema: JsonSchemaValue
    ) -> JsonSchemaValue:
        omit_none = (
            {
                field.name
                for field in dataclasses.fields(cls)
                if field.metadata.get("omit_none")
            }
            if dataclasses.is_dataclass(cls)
            else set()
        )
        model_fields = cls.model_fields if issubclass(cls, BaseModel) else {}
        raw_props = json_schema.get("properties", {})
        properties: dict[str, JsonSchemaValue] = {}
        for name, raw_prop in raw_props.items():
            prop = dict(raw_prop)
            prop.pop("default", None)
            if name in omit_none:
                prop = _without_null(prop)
            elif (
                name in model_fields
                and model_fields[name].metadata
                and isinstance(prop.get("anyOf"), list)
                and len(prop["anyOf"]) == 2
                and isinstance(prop["anyOf"][0], dict)
                and prop["anyOf"][1] == {"type": "null"}
            ):
                first = dict(prop["anyOf"][0])
                hoisted = {
                    key: first.pop(key) for key in _NUMERIC_CONSTRAINTS if key in first
                }
                if hoisted:
                    prop = {**prop, "anyOf": [first, prop["anyOf"][1]], **hoisted}
            prop["description"] = _describe(cls, name)
            properties[name] = prop
        out: JsonSchemaValue = {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        }
        required = (
            json_schema.get("required")
            if typing.is_typeddict(cls)
            else [name for name in properties if name not in omit_none]
        )
        if required:
            out["required"] = required
        return out

    def model_schema(self, schema: CoreSchema) -> JsonSchemaValue:
        return self._enrich_object(schema["cls"], super().model_schema(schema))

    def dataclass_schema(self, schema: CoreSchema) -> JsonSchemaValue:
        return self._enrich_object(schema["cls"], super().dataclass_schema(schema))

    def typed_dict_schema(self, schema: CoreSchema) -> JsonSchemaValue:
        return self._enrich_object(schema["cls"], super().typed_dict_schema(schema))


def _inline_non_objects(
    node: object, inlined_defs: Mapping[str, JsonSchemaValue]
) -> object:
    if isinstance(node, list):
        return [_inline_non_objects(item, inlined_defs) for item in node]
    if not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        name = ref.removeprefix("#/$defs/")
        if name in inlined_defs:
            resolved = _inline_non_objects(inlined_defs[name], inlined_defs)
            assert isinstance(resolved, dict)
            merged = dict(resolved)
            for key, value in node.items():
                if key != "$ref":
                    merged[key] = _inline_non_objects(value, inlined_defs)
            return merged
    return {key: _inline_non_objects(val, inlined_defs) for key, val in node.items()}


def _split_defs(
    defs: Mapping[str, JsonSchemaValue],
) -> tuple[dict[str, JsonSchemaValue], dict[str, JsonSchemaValue]]:
    inlined: dict[str, JsonSchemaValue] = {}
    objects: dict[str, JsonSchemaValue] = {}
    for name, definition in defs.items():
        if isinstance(definition, dict) and "properties" not in definition:
            cleaned = {
                key: value
                for key, value in definition.items()
                if key not in ("title", "description")
            }
            if isinstance(cleaned.get("enum"), list) and len(cleaned["enum"]) == 1:
                cleaned = {
                    "const": cleaned["enum"][0],
                    **{k: v for k, v in cleaned.items() if k != "enum"},
                }
            inlined[name] = cleaned
        else:
            objects[name] = definition
    return inlined, objects


def _raw_contract_schema(cls: type) -> JsonSchemaValue:
    return _CONTRACT_ADAPTERS[cls].json_schema(
        mode="serialization", schema_generator=SedimentJsonSchema
    )


def _raw_type_schema(annotation: object) -> JsonSchemaValue:
    try:
        adapter: TypeAdapter[object] = TypeAdapter(annotation)
    except PydanticSchemaGenerationError as exc:
        raise SystemExit(f"error: unsupported reference type: {annotation!r}") from exc
    return adapter.json_schema(
        mode="serialization", schema_generator=SedimentJsonSchema
    )


def _finalize_schema(raw: JsonSchemaValue) -> JsonSchemaValue:
    defs = raw.pop("$defs", {})
    inlined, obj_defs = _split_defs(defs)
    body = _inline_non_objects(raw, inlined)
    assert isinstance(body, dict)
    if obj_defs:
        body["$defs"] = _inline_non_objects(obj_defs, inlined)
    return body


def schema_for_type(annotation: object) -> JsonSchemaValue:
    """Generate a canonical JSON Schema fragment for a single Python type."""
    if annotation is Never:
        raise SystemExit("error: standalone Never has no object JSON Schema")
    return _finalize_schema(_raw_type_schema(annotation))


def render_json_schema(contract: SchemaContract) -> JsonSchemaValue:
    body = _finalize_schema(_raw_contract_schema(contract.python_type_object))
    defs = body.pop("$defs", None)
    schema: JsonSchemaValue = {
        "$schema": SCHEMA_DIALECT,
        "$id": contract.schema_id,
        "title": contract.python_type_object.__name__,
        "description": contract.purpose,
        **body,
    }
    if defs is not None:
        schema["$defs"] = defs
    return schema


def _anchor(name: str) -> str:
    return f"[`{name}`](#{name.lower()})"


def _render_schema_type(
    schema: object,
    defs: Mapping[str, JsonSchemaValue],
    known: set[str],
) -> str:
    if schema is False:
        return "never (must be empty)"
    if not isinstance(schema, Mapping):
        return "any JSON value"
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        name = ref.removeprefix("#/$defs/")
        if name in known:
            return _anchor(name)
        target = defs.get(name)
        if isinstance(target, Mapping) and "properties" in target:
            return f"object (`{name}`)"
        if target is not None:
            return _render_schema_type(target, defs, known)
    branches = schema.get("anyOf")
    if isinstance(branches, list):
        seen = [_render_schema_type(branch, defs, known) for branch in branches]
        return " or ".join(dict.fromkeys(seen))
    if "const" in schema:
        return f"`{schema['const']}`"
    enum_values = schema.get("enum")
    if isinstance(enum_values, list):
        return " or ".join(f"`{value}`" for value in enum_values)
    json_type = schema.get("type")
    if json_type == "array":
        if "items" in schema:
            return f"array of {_render_schema_type(schema['items'], defs, known)}"
        prefix_items = schema.get("prefixItems")
        if isinstance(prefix_items, list) and prefix_items:
            return f"array of {_render_schema_type(prefix_items[0], defs, known)}"
        return "array of any"
    if json_type == "string":
        if schema.get("format") == "date-time":
            return "string (RFC 3339)"
        if schema.get("format") == "decimal":
            return "decimal string"
        return "string"
    if json_type in ("boolean", "integer", "number", "object", "null"):
        return str(json_type)
    return "any JSON value"


def render_type(annotation: object, known: set[str]) -> str:
    """Render a standalone Python annotation via Pydantic's JSON Schema."""
    if annotation is Never:
        return "never (must be empty)"
    raw = _raw_type_schema(annotation)
    return _render_schema_type(raw, raw.get("$defs", {}), known)


def render() -> str:
    known = {cls.__name__ for _, _, members in GROUPS for cls, _ in members} | {
        enum_cls.__name__ for enum_cls, _ in ENUMS
    }
    contracts_by_type = {
        contract.python_type_object: contract for contract in CONTRACTS
    }
    lines = [_HEADER, "## Type index", ""]
    lines += markdown_table(
        ["Group", "Types"],
        [
            (title, ", ".join(_anchor(cls.__name__) for cls, _ in members))
            for title, _, members in GROUPS
        ]
        + [("Enumerations", ", ".join(_anchor(cls.__name__) for cls, _ in ENUMS))],
    )

    for title, blurb, members in GROUPS:
        lines += [f"## {title}", "", blurb, ""]
        for cls, purpose in members:
            contract = contracts_by_type[cls]
            raw = _raw_contract_schema(cls)
            defs = raw.get("$defs", {})
            required = set(raw.get("required", ()))
            rows = [
                (
                    f"`{name}`",
                    _render_schema_type(prop, defs, known)
                    + ("" if name in required else " (optional)"),
                    _reference_description(cls, name),
                )
                for name, prop in raw["properties"].items()
            ]
            lines += [
                f"### {cls.__name__}",
                "",
                REFERENCE_PURPOSES.get(cls.__name__, purpose),
                "",
                f"Canonical schema: [JSON Schema, version {contract.version}]"
                f"(../../{contract.output_path.as_posix()}). "
                f"ID: `{contract.schema_id}`.",
                "",
            ]
            lines += markdown_table(["Field", "Type", "Meaning"], rows)

    lines += ["## Enumerations", ""]
    for enum_cls, purpose in ENUMS:
        values = ", ".join(f"`{member.value}`" for member in enum_cls)
        lines += [f"### {enum_cls.__name__}", "", purpose, "", f"Values: {values}", ""]

    return "\n".join(lines).rstrip() + "\n"


def render_catalog() -> str:
    payload = {
        "$schema": SCHEMA_DIALECT,
        "contracts": [
            {
                "schema_id": contract.schema_id,
                "schema_version": contract.version,
                "python_type": contract.python_type,
                "artifact_family": contract.artifact_family,
                "output_path": contract.output_path.as_posix(),
            }
            for contract in CONTRACTS
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def _rendered_files() -> dict[Path, str]:
    files: dict[Path, str] = {OUT_PATH: render(), CATALOG_PATH: render_catalog()}
    for contract in CONTRACTS:
        files[REPO_ROOT / contract.output_path] = (
            json.dumps(
                render_json_schema(contract),
                indent=2,
                ensure_ascii=False,
            )
            + "\n"
        )
    return files


def _canonical_json(document: str) -> str:
    return json.dumps(json.loads(document), sort_keys=True, separators=(",", ":"))


def compatibility_errors(
    previous_schemas: Mapping[str, str],
    current_schemas: Mapping[str, str],
) -> list[str]:
    """Reject removal or mutation of an already published id/version pair."""
    errors: list[str] = []
    for path, previous in sorted(previous_schemas.items()):
        current = current_schemas.get(path)
        if current is None:
            errors.append(f"{path} removed after publication")
            continue
        try:
            unchanged = _canonical_json(previous) == _canonical_json(current)
        except (TypeError, ValueError):
            unchanged = False
        if not unchanged:
            errors.append(f"{path} changed under its published schema id and version")
    return errors


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO_ROOT, check=True, capture_output=True, text=True
    ).stdout


def _published_schemas_at(revision: str) -> dict[str, str]:
    """Read every published version from Git, including inactive catalog history."""
    tree = _git(
        "rev-parse", "--verify", "--end-of-options", f"{revision}^{{tree}}"
    ).strip()
    listing = _git("ls-tree", "-r", "--name-only", "-z", tree, "--", "schemas/")
    return {
        path: _git("show", f"{tree}:{path}")
        for path in listing.split("\0")
        if re.search(r"/v[0-9]+\.json$", path)
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if any committed schema output differs from generation",
    )
    parser.add_argument(
        "--compatibility-base",
        metavar="REVISION",
        help="reject mutation or removal of schemas published at REVISION",
    )
    args = parser.parse_args(argv)
    status = sync_generated_files(
        _rendered_files(),
        check=args.check,
        command="uv run python scripts/gen_schema_docs.py",
        current_message=(
            "canonical schemas and schema reference are current"
            if args.check and args.compatibility_base is None
            else None
        ),
        root=REPO_ROOT,
    )
    if status != 0 or not args.check or args.compatibility_base is None:
        return status
    try:
        previous = _published_schemas_at(args.compatibility_base)
    except subprocess.CalledProcessError as error:
        print(
            f"error: cannot read schema compatibility base "
            f"{args.compatibility_base!r}: {error.stderr.strip()}",
            file=sys.stderr,
        )
        return 1
    current = {
        path: (REPO_ROOT / path).read_text(encoding="utf-8")
        for path in previous
        if (REPO_ROOT / path).exists()
    }
    errors = compatibility_errors(previous, current)
    if errors:
        for error in errors:
            print(f"error: incompatible canonical schema: {error}", file=sys.stderr)
        return 1
    print("canonical schemas and schema reference are current")
    return 0


if __name__ == "__main__":
    sys.exit(main())
