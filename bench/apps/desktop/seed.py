"""Deterministic desktop fixture records shared by GTK and AppKit backends."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DesktopSeed:
    tenant: str
    target_id: int
    target_label: str
    target_detail: str
    sibling_id: int
    main_records: tuple[dict[str, Any], ...]
    sibling_records: tuple[dict[str, Any], ...]

    def expected(self) -> dict[str, Any]:
        return {
            "record_id": self.target_id,
            "tenant": self.tenant,
            "label": self.target_label,
            "detail": self.target_detail,
            "sibling_id": self.sibling_id,
        }


def _sibling_id(target_id: int) -> int:
    reversed_digits = int(str(target_id)[::-1])
    if reversed_digits != target_id and reversed_digits > 0:
        return reversed_digits
    return target_id + 1


def build_desktop_seed(
    *,
    seed: int,
    tenant: str,
    query: str,
    target_id: int,
    fault: str | None,
) -> DesktopSeed:
    """Build deterministic records and sibling-window decoys."""
    rng = random.Random(seed)
    label = f"Record {target_id} — {tenant}"
    detail = f"detail-{tenant}-{target_id}"
    sibling_id = _sibling_id(target_id)
    main_records: list[dict[str, Any]] = [
        {
            "id": target_id,
            "label": label,
            "detail": detail,
            "status": "open",
            "amount": 100 + rng.randrange(50),
        }
    ]
    for offset in range(1, 7):
        rid = target_id + offset
        main_records.append(
            {
                "id": rid,
                "label": f"Record {rid} — {tenant}",
                "detail": f"detail-{tenant}-{rid}",
                "status": "open",
                "amount": 10 + rng.randrange(40),
            }
        )
    if fault == "duplicate_windows":
        main_records.append(
            {
                "id": sibling_id,
                "label": label,
                "detail": f"detail-{tenant}-{sibling_id}",
                "status": "open",
                "amount": 250,
            }
        )
    main_records.sort(key=lambda row: row["id"])
    sibling_records = [
        {
            "id": sibling_id,
            "label": label,
            "detail": f"detail-{tenant}-{sibling_id}",
            "status": "open",
            "amount": 250,
        },
        {
            "id": target_id + 1000,
            "label": f"Record {target_id + 1000} — sibling window",
            "detail": f"detail-{tenant}-{target_id + 1000}",
            "status": "open",
            "amount": 300,
        },
    ]
    return DesktopSeed(
        tenant=tenant,
        target_id=target_id,
        target_label=label,
        target_detail=detail,
        sibling_id=sibling_id,
        main_records=tuple(main_records),
        sibling_records=tuple(sibling_records),
    )
