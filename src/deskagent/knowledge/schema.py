"""Strict, versioned knowledge documents and JSON Schema exports (ticket 10).

The knowledge store only accepts declarative, closed JSON objects: a map of
stable semantic anchors/transitions, a set of narrowing rules and a flat
straight-line skill.  Every model inherits :class:`WireModel`, so strict JSON
types, closed objects, NUL/duplicate-key/size/depth limits and explicit nulls
apply before any local validation or storage.

No module here reads a display, network, provider credential or user profile
at import time.  Optional drivers are never imported.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Self, cast

from pydantic import Field, TypeAdapter, field_validator, model_validator

from ..contracts.types import (
    PROTOCOL_VERSION,
    CheckOp,
    JsonScalar,
    OpaqueId,
    PosInt,
    RegisteredId,
    ResourceRef,
    WireModel,
    parse_rfc3339_utc,
)

__all__ = [
    "BUILTIN_SCHEMA_FILES",
    "JSON_SCHEMA_DIALECT",
    "Anchor",
    "BundleManifest",
    "DestinationPredicate",
    "Fingerprint",
    "KnowledgeModel",
    "MapDocument",
    "NamedCheck",
    "Rule",
    "RuleFile",
    "RuleSource",
    "Screen",
    "Skill",
    "SkillStep",
    "Transition",
    "build_knowledge_schemas",
    "canonical_json_bytes",
    "canonical_json_text",
    "check_knowledge_schemas",
    "knowledge_model_schema",
    "main",
    "write_knowledge_schemas",
]

JSON_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
BUILTIN_SCHEMA_FILES = ("map.json", "rule.json", "skill.json")

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SCOPE_RE = re.compile(r"^(\$scope|[0-9a-f]{64}|[A-Za-z0-9][A-Za-z0-9_.:-]{0,127})$")
_REQUIRE_RE = re.compile(r"^(deny|confirm|[A-Za-z0-9][A-Za-z0-9_.:-]{0,127})$")
_RFC3339_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")


class KnowledgeModel(WireModel):
    """Closed strict model with explicit version-1 checks."""

    @field_validator("v", mode="before", check_fields=False)
    @classmethod
    def _check_v1(cls, value: Any) -> int:
        if type(value) is not int or value != PROTOCOL_VERSION:
            raise ValueError("version must be integer 1")
        return value


class RuleSource(StrEnum):
    LOCAL_OPERATOR = "local_operator"
    BUNDLED_PROFILE = "bundled_profile"


class Fingerprint(KnowledgeModel):
    """Trusted capability fingerprint matched exactly against a runtime context."""

    profile_version: str
    origin: str | None
    bundle_id: str | None
    account_scope: str
    locale: str
    app_build: str | None
    required_anchors: list[OpaqueId]

    @field_validator("profile_version", "account_scope", "locale")
    @classmethod
    def _check_nonempty(cls, value: str) -> str:
        if not value.strip() or len(value.encode("utf-8")) > 256:
            raise ValueError("fingerprint fields must be non-empty short strings")
        return value

    @field_validator("origin", "bundle_id", "app_build")
    @classmethod
    def _check_optional_text(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or len(value.encode("utf-8")) > 512):
            raise ValueError("optional fingerprint fields must be non-empty when present")
        return value

    @field_validator("required_anchors")
    @classmethod
    def _check_required_anchors(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("fingerprint requires at least one required anchor")
        if len(set(value)) != len(value):
            raise ValueError("required_anchors must be unique")
        return value

    @model_validator(mode="after")
    def _check_shape(self) -> Self:
        if (self.origin is None) == (self.bundle_id is None):
            raise ValueError("fingerprint requires exactly one of origin or bundle_id")
        if self.account_scope not in ("$scope",) and not self.account_scope.strip():
            raise ValueError("account_scope must be $scope or a non-empty scope value")
        return self


class Anchor(KnowledgeModel):
    """Stable semantic anchor: a UI role/name[/ancestor] or a registered operation."""

    id: OpaqueId
    role: str | None
    name: str | None
    ancestor: str | None
    operation: RegisteredId | None
    params: list[OpaqueId] | None

    @field_validator("role", "name", "ancestor")
    @classmethod
    def _check_optional_label(cls, value: str | None) -> str | None:
        if value is not None and (
            not value.strip() or "\x00" in value or len(value.encode("utf-8")) > 256
        ):
            raise ValueError("anchor role/name/ancestor must be non-empty safe text")
        return value

    @field_validator("params")
    @classmethod
    def _check_params(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and (not value or len(set(value)) != len(value)):
            raise ValueError("operation anchor params must be non-empty and unique")
        return value

    @model_validator(mode="after")
    def _check_kind(self) -> Self:
        ui = self.role is not None or self.name is not None or self.ancestor is not None
        op = self.operation is not None or self.params is not None
        if ui and op:
            raise ValueError("anchor cannot be both a UI anchor and an operation anchor")
        if not ui and not op:
            raise ValueError("anchor must define role/name or an operation")
        if op:
            if self.operation is None or self.params is None:
                raise ValueError("operation anchor requires operation and params")
            if self.role is not None or self.name is not None or self.ancestor is not None:
                raise ValueError("operation anchor cannot carry UI fields")
        else:
            if self.role is None or not self.role.strip():
                raise ValueError("UI anchor requires a role")
            if self.name is None or not self.name.strip():
                raise ValueError("UI anchor requires a stable name")
            if self.params is not None:
                raise ValueError("UI anchor cannot carry operation params")
        return self


class Transition(KnowledgeModel):
    """Allowed screen transition triggered by an anchor."""

    to: OpaqueId
    via: OpaqueId
    destination: OpaqueId | None


class DestinationPredicate(KnowledgeModel):
    """Reviewed predicate required on the fresh observation after a transition."""

    screen: OpaqueId | None
    facts: dict[OpaqueId, JsonScalar]
    anchors: list[OpaqueId]
    check: OpaqueId | None

    @field_validator("anchors")
    @classmethod
    def _check_anchor_list(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("destination anchors must be unique")
        return value

    @model_validator(mode="after")
    def _check_nonempty(self) -> Self:
        if self.screen is None and not self.facts and not self.anchors and self.check is None:
            raise ValueError("destination predicate must constrain screen, facts, anchors or check")
        return self


class NamedCheck(KnowledgeModel):
    """Named local precondition/postcondition over trusted facts, nodes or a reader."""

    kind: Literal["fact", "anchor", "reader"]
    fact: OpaqueId | None
    op: CheckOp | None
    value: JsonScalar
    slot: OpaqueId | None
    anchor: OpaqueId | None
    state: Literal["present", "absent"] | None
    reader: RegisteredId | None
    subject: ResourceRef | None
    field: RegisteredId | None

    @field_validator("op", mode="before")
    @classmethod
    def _coerce_check_op(cls, value: Any) -> Any:
        if isinstance(value, str) and not isinstance(value, CheckOp):
            try:
                return CheckOp(value)
            except ValueError as exc:
                raise ValueError("op must be eq, exists, absent or contains") from exc
        return value

    @model_validator(mode="after")
    def _check_kind(self) -> Self:
        if self.kind == "fact":
            if (
                self.fact is None
                or self.op is None
                or self.slot is not None
                or self.anchor is not None
                or self.state is not None
                or self.reader is not None
                or self.subject is not None
                or self.field is not None
            ):
                raise ValueError("fact check requires fact/op/value and no other bindings")
            if self.op in (CheckOp.EXISTS, CheckOp.ABSENT):
                if self.value is not None:
                    raise ValueError("exists/absent fact check must have value null")
            elif self.op in (CheckOp.EQ, CheckOp.CONTAINS) and self.value is None:
                raise ValueError("eq/contains fact check requires a scalar value")
            return self
        if self.kind == "anchor":
            if (
                self.anchor is None
                or self.state is None
                or self.fact is not None
                or self.op is not None
                or self.value is not None
                or self.slot is not None
                or self.reader is not None
                or self.subject is not None
                or self.field is not None
            ):
                raise ValueError("anchor check requires anchor/state and no other bindings")
            return self
        if (
            self.reader is None
            or self.subject is None
            or self.field is None
            or self.op is None
            or self.fact is not None
            or self.value is not None
            or self.anchor is not None
            or self.state is not None
        ):
            raise ValueError("reader check requires reader/subject/field/op")
        if self.op in (CheckOp.EXISTS, CheckOp.ABSENT) and self.slot is not None:
            raise ValueError("reader exists/absent check must have slot null")
        if self.op in (CheckOp.EQ, CheckOp.CONTAINS) and self.slot is None:
            raise ValueError("reader eq/contains check requires an expected slot")
        return self


class Screen(KnowledgeModel):
    id: OpaqueId
    entry: bool
    anchors: list[Anchor]
    allowed_transitions: list[Transition]
    destinations: dict[OpaqueId, DestinationPredicate]

    @model_validator(mode="after")
    def _check_screen(self) -> Self:
        if not self.anchors:
            raise ValueError("screen requires at least one anchor")
        anchor_ids = [anchor.id for anchor in self.anchors]
        if len(set(anchor_ids)) != len(anchor_ids):
            raise ValueError("screen anchor ids must be unique")
        targets = [transition.to for transition in self.allowed_transitions]
        if len(set(targets)) != len(targets):
            raise ValueError("screen may define at most one transition per destination")
        return self


class MapDocument(KnowledgeModel):
    """Reviewed map of stable anchors, screens and expected destinations."""

    v: Literal[1]
    app: OpaqueId
    fingerprint: Fingerprint
    screens: list[Screen]
    checks: dict[OpaqueId, NamedCheck]

    @model_validator(mode="after")
    def _check_map(self) -> Self:
        if not self.screens:
            raise ValueError("map requires at least one screen")
        screen_ids = [screen.id for screen in self.screens]
        if len(set(screen_ids)) != len(screen_ids):
            raise ValueError("screen ids must be unique")
        entries = [screen for screen in self.screens if screen.entry]
        if len(entries) != 1:
            raise ValueError("map requires exactly one entry screen")
        all_anchor_ids: list[str] = []
        for screen in self.screens:
            all_anchor_ids.extend(anchor.id for anchor in screen.anchors)
        if len(set(all_anchor_ids)) != len(all_anchor_ids):
            raise ValueError("anchor ids must be globally unique in a map")
        entry_anchor_ids = sorted(anchor.id for anchor in entries[0].anchors)
        if sorted(self.fingerprint.required_anchors) != entry_anchor_ids:
            raise ValueError(
                "fingerprint.required_anchors must equal the entry screen's anchor set"
            )
        known_screens = set(screen_ids)
        known_anchors = set(all_anchor_ids)
        screen_by_id = {screen.id: screen for screen in self.screens}
        for screen in self.screens:
            for transition in screen.allowed_transitions:
                if transition.to not in known_screens:
                    raise ValueError("transition target screen is not defined")
                if transition.via not in known_anchors:
                    raise ValueError("transition anchor is not defined")
                if (
                    transition.destination is not None
                    and transition.destination not in screen.destinations
                ):
                    raise ValueError("transition destination predicate is not defined")
            for name, destination in screen.destinations.items():
                if not _SAFE_NAME_RE.fullmatch(name):
                    raise ValueError("destination name must be a safe identifier")
                if destination.screen is not None and destination.screen not in known_screens:
                    raise ValueError("destination screen is not defined")
                for anchor_id in destination.anchors:
                    if anchor_id not in known_anchors:
                        raise ValueError("destination anchor is not defined")
                if destination.check is not None and destination.check not in self.checks:
                    raise ValueError("destination check is not defined")
                if (
                    destination.screen is not None
                    and destination.screen == screen.id
                    and not destination.facts
                    and not destination.anchors
                    and destination.check is None
                ):
                    raise ValueError("destination predicate must constrain state")
        for check in self.checks.values():
            if check.kind == "anchor":
                if check.anchor not in known_anchors:
                    raise ValueError("named check references an unknown anchor")
            elif (
                check.kind == "reader"
                and check.op is not None
                and check.op in (CheckOp.EQ, CheckOp.CONTAINS)
                and check.slot is None
            ):
                raise ValueError("reader named check requires a slot")
        if not screen_by_id:  # pragma: no cover - guarded by non-empty screens
            raise ValueError("map has no screens")
        return self


class Rule(KnowledgeModel):
    """Declarative narrowing rule evaluated over trusted typed facts only."""

    id: OpaqueId
    revision: PosInt
    scope: str
    source: RuleSource
    when: dict[OpaqueId, JsonScalar]
    require: str
    expires_utc: str | None

    @field_validator("scope")
    @classmethod
    def _check_scope(cls, value: str) -> str:
        if _SCOPE_RE.fullmatch(value) is None:
            raise ValueError("rule scope must be $scope or a concrete scope hash/identifier")
        return value

    @field_validator("expires_utc")
    @classmethod
    def _check_expiry(cls, value: str | None) -> str | None:
        if value is not None:
            if _RFC3339_UTC_RE.fullmatch(value) is None:
                raise ValueError("expires_utc must be RFC3339 UTC with Z or null")
            try:
                parse_rfc3339_utc(value)
            except ValueError as exc:
                raise ValueError("expires_utc is not a valid UTC timestamp") from exc
        return value

    @field_validator("require")
    @classmethod
    def _check_require(cls, value: str) -> str:
        if _REQUIRE_RE.fullmatch(value) is None or value in {
            "allow",
            "permit",
            "grant",
            "approve",
            "bypass",
        }:
            raise ValueError("require must be deny, confirm or a registered narrowing check id")
        return value

    @field_validator("when")
    @classmethod
    def _check_when(cls, value: dict[str, JsonScalar]) -> dict[str, JsonScalar]:
        for key, item in value.items():
            if "\x00" in key or len(key) > 128:
                raise ValueError("rule condition fact name is invalid")
            if isinstance(item, (dict, list, tuple)):
                raise ValueError("rule conditions allow scalar equality only")
        return value


class RuleFile(KnowledgeModel):
    v: Literal[1]
    rules: list[Rule]

    @model_validator(mode="after")
    def _check_unique_rules(self) -> Self:
        ids = [rule.id for rule in self.rules]
        if len(set(ids)) != len(ids):
            raise ValueError("rule ids must be unique in one bundle")
        return self


class SkillStep(KnowledgeModel):
    op: Literal["click", "fill", "press", "scroll", "invoke", "inspect"]
    anchor: OpaqueId
    bind: dict[OpaqueId, OpaqueId]
    check: OpaqueId


class Skill(KnowledgeModel):
    """Flat, bounded straight-line procedure with no values or expressions."""

    v: Literal[1]
    name: RegisteredId
    version: PosInt
    entry: OpaqueId
    inputs: dict[OpaqueId, Literal["text", "int", "bool", "resource"]]
    steps: list[SkillStep] = Field(min_length=1, max_length=12)
    post: list[OpaqueId]
    on_failure: Literal["stop_refresh"]

    @field_validator("post")
    @classmethod
    def _check_post(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("post checks must be unique")
        return value


class BundleManifest(KnowledgeModel):
    v: Literal[1]
    format: Literal["deskagent.knowledge.bundle.v1"]
    scope_hash: str
    app: OpaqueId
    name: RegisteredId
    version: PosInt
    files: dict[str, str]
    digest: str
    review_ref: str
    prior_digest: str | None

    @field_validator("scope_hash", "digest")
    @classmethod
    def _check_hash(cls, value: str) -> str:
        if _HEX64_RE.fullmatch(value) is None:
            raise ValueError("hash must be lowercase sha256 hex")
        return value

    @field_validator("prior_digest")
    @classmethod
    def _check_prior(cls, value: str | None) -> str | None:
        if value is not None and _HEX64_RE.fullmatch(value) is None:
            raise ValueError("prior_digest must be lowercase sha256 hex or null")
        return value

    @field_validator("review_ref")
    @classmethod
    def _check_review_ref(cls, value: str) -> str:
        if not value.strip() or "\x00" in value or len(value.encode("utf-8")) > 256:
            raise ValueError("review_ref must be a non-empty safe local reference")
        return value

    @field_validator("files")
    @classmethod
    def _check_files(cls, value: dict[str, str]) -> dict[str, str]:
        if set(value) != {"map.json", "rules.json", "skill.json"}:
            raise ValueError("manifest must list map.json, rules.json and skill.json")
        for digest in value.values():
            if _HEX64_RE.fullmatch(digest) is None:
                raise ValueError("file digests must be lowercase sha256 hex")
        return value

    @model_validator(mode="after")
    def _check_manifest(self) -> Self:
        if "." not in self.name:
            raise ValueError("skill name must be an app-qualified identifier")
        return self


def canonical_json_bytes(value: Any) -> bytes:
    """Deterministic UTF-8 canonical JSON used for storage and digests."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def canonical_json_text(value: Any) -> str:
    return canonical_json_bytes(value).decode("utf-8")


def _schema_text(schema: Mapping[str, object]) -> str:
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"


def knowledge_model_schema(model: type[KnowledgeModel]) -> dict[str, object]:
    raw = model.model_json_schema(mode="validation")
    schema = cast(dict[str, object], raw)
    # Match ticket-01 schema pattern hardening for opaque/refusals.
    schema["$schema"] = JSON_SCHEMA_DIALECT
    return schema


def _rule_union_schema() -> dict[str, object]:
    """Rule schema accepts one Rule object or a canonical version-1 rule file."""
    rule_or_file: Any = Rule | RuleFile
    adapter: TypeAdapter[Any] = TypeAdapter(rule_or_file)
    schema = cast(dict[str, object], adapter.json_schema(mode="validation"))
    schema["$schema"] = JSON_SCHEMA_DIALECT
    schema["title"] = "Rule"
    schema["description"] = (
        "One declarative narrowing rule, or a version-1 rule file containing "
        "a rules array of Rule objects."
    )
    return schema


def build_knowledge_schemas() -> dict[str, str]:
    """Return ``{filename: canonical schema text}`` for knowledge exports."""
    artifacts: dict[str, str] = {
        "map.json": _schema_text(knowledge_model_schema(MapDocument)),
        "rule.json": _schema_text(_rule_union_schema()),
        "skill.json": _schema_text(knowledge_model_schema(Skill)),
    }
    return artifacts


def default_knowledge_schema_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "schemas" / "v1"


def write_knowledge_schemas(out_dir: Path | None = None) -> list[Path]:
    target = out_dir if out_dir is not None else default_knowledge_schema_dir()
    target.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for filename, content in build_knowledge_schemas().items():
        path = target / filename
        path.write_text(content, encoding="utf-8")
        written.append(path)
    return written


def check_knowledge_schemas(out_dir: Path | None = None) -> list[str]:
    target = out_dir if out_dir is not None else default_knowledge_schema_dir()
    expected = build_knowledge_schemas()
    problems: list[str] = []
    for filename, content in expected.items():
        path = target / filename
        if not path.exists():
            problems.append(f"missing schema file: {path}")
            continue
        if path.read_text(encoding="utf-8") != content:
            problems.append(f"schema differs from regenerated output: {path}")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate or verify knowledge schemas/v1")
    parser.add_argument("--check", action="store_true", help="verify without writing")
    parser.add_argument("--out", type=Path, default=None, help="output directory")
    args = parser.parse_args(argv)
    out_dir: Path = args.out if args.out is not None else default_knowledge_schema_dir()
    if args.check:
        problems = check_knowledge_schemas(out_dir)
        if problems:
            for problem in problems:
                print(problem, file=sys.stderr)
            return 1
        print(f"knowledge schemas ok: {out_dir}")
        return 0
    written = write_knowledge_schemas(out_dir)
    print(f"wrote {len(written)} knowledge schema files to {out_dir}")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI wrapper
    raise SystemExit(main())
