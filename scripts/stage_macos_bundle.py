#!/usr/bin/env python3
"""Stage frozen manifest inputs and clean build identity into a macOS bundle.

The signed app runs the benchmark harness from its bundled site-packages
without a git checkout.  This build-time step copies every manifest-pinned
input and writes bench/build_metadata.json with the true clean source identity;
installed live evaluation rejects missing/dirty/mismatched staged metadata
before any provider spend.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--source", type=Path, default=None)
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root / "src") not in sys.path:
        sys.path.insert(0, str(repo_root / "src"))
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    try:
        from bench.matrix import load_release_manifest, stage_build_bundle

        source = args.source.resolve() if args.source is not None else repo_root
        manifest = load_release_manifest(source / "bench" / "manifests" / "release.json")
        metadata = stage_build_bundle(
            manifest, source_root=source, destination_root=args.destination
        )
    except Exception as exc:
        print(f"BLOCKED: failed to stage live build inputs: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "staged": True,
                "build_id": metadata.get("build_id"),
                "pins": len(metadata.get("pins_sha256", {})),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
