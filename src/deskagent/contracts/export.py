"""Generate stable JSON Schema 2020-12 artifacts for every wire object."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel

from .actions import Intent, Proposal, Result
from .types import Check, Frame, Node, Observation, Scope, Slot, Task, Verdict

__all__ = [
    "SCHEMA_MODELS",
    "build_schemas",
    "check_schemas",
    "default_schema_dir",
    "main",
    "write_schemas",
]

SCHEMA_MODELS: tuple[tuple[str, type[BaseModel]], ...] = (
    ("task.json", Task),
    ("slot.json", Slot),
    ("check.json", Check),
    ("node.json", Node),
    ("frame.json", Frame),
    ("observation.json", Observation),
    ("scope.json", Scope),
    ("verdict.json", Verdict),
    ("proposal.json", Proposal),
    ("intent.json", Intent),
    ("result.json", Result),
)
PROPOSE_TOOL_FILE = "propose.tool.json"
JSON_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"


def default_schema_dir() -> Path:
    """Repository ``schemas/v1`` directory when running from a checkout."""
    return Path(__file__).resolve().parents[3] / "schemas" / "v1"


def _schema_text(schema: Mapping[str, object]) -> str:
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"


_SCHEMA_PATTERN_HARDENING: dict[str, str] = {
    r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$": (r"^(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"),
    r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$": (
        r"^(?!.*\.\.)(?!.*://)[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
    ),
}


def _harden_schema_patterns(value: Any) -> Any:
    """Express Python-side ``..``/``://`` refusals in exported JSON Schema regexes."""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if key == "pattern" and isinstance(item, str):
                result[key] = _SCHEMA_PATTERN_HARDENING.get(item, item)
            elif key == "patternProperties" and isinstance(item, dict):
                result[key] = {
                    _SCHEMA_PATTERN_HARDENING.get(pattern, pattern): _harden_schema_patterns(
                        subschema
                    )
                    for pattern, subschema in item.items()
                }
            else:
                result[key] = _harden_schema_patterns(item)
        return result
    if isinstance(value, list):
        return [_harden_schema_patterns(item) for item in value]
    return value


def _model_schema(model: type[BaseModel]) -> dict[str, object]:
    raw = model.model_json_schema(mode="validation")
    schema = cast(dict[str, object], _harden_schema_patterns(raw))
    schema["$schema"] = JSON_SCHEMA_DIALECT
    return schema


def build_schemas() -> dict[str, str]:
    """Return ``{filename: file_text}`` for all generated schema artifacts."""
    artifacts: dict[str, str] = {}
    for filename, model in SCHEMA_MODELS:
        artifacts[filename] = _schema_text(_model_schema(model))

    proposal_schema = _model_schema(Proposal)
    tool_definition: dict[str, object] = {
        "name": "propose",
        "description": (
            "Return exactly one JSON proposal object for the current observation. "
            "Use JSON null explicitly for unused nullable fields."
        ),
        "input_schema": proposal_schema,
    }
    artifacts[PROPOSE_TOOL_FILE] = _schema_text(tool_definition)
    return artifacts


def write_schemas(out_dir: Path | None = None) -> list[Path]:
    """Write all generated schema files, creating the directory if needed."""
    target = out_dir if out_dir is not None else default_schema_dir()
    target.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for filename, content in build_schemas().items():
        path = target / filename
        path.write_text(content, encoding="utf-8")
        written.append(path)
    return written


def check_schemas(out_dir: Path | None = None) -> list[str]:
    """Return discrepancies between generated schemas and files on disk."""
    target = out_dir if out_dir is not None else default_schema_dir()
    expected = build_schemas()
    problems: list[str] = []
    for filename, content in expected.items():
        path = target / filename
        if not path.exists():
            problems.append(f"missing schema file: {path}")
            continue
        actual = path.read_text(encoding="utf-8")
        if actual != content:
            problems.append(f"schema differs from regenerated output: {path}")
    if target.exists():
        for path in sorted(target.glob("*.json")):
            if path.name not in expected:
                problems.append(f"unexpected schema file: {path}")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate or verify schemas/v1")
    parser.add_argument("--check", action="store_true", help="verify without writing")
    parser.add_argument("--out", type=Path, default=None, help="output directory")
    args = parser.parse_args(argv)
    out_dir: Path = args.out if args.out is not None else default_schema_dir()
    if args.check:
        problems = check_schemas(out_dir)
        if problems:
            for problem in problems:
                print(problem, file=sys.stderr)
            return 1
        print(f"schemas ok: {out_dir}")
        return 0
    written = write_schemas(out_dir)
    print(f"wrote {len(written)} schema files to {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
