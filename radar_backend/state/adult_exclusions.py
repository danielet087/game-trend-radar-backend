"""Read the required Steam adult-exclusion ledger without fallback state."""
from __future__ import annotations

import json
from pathlib import Path

from radar_backend.domain.adult_exclusions import (
    EXCLUDED_DESCRIPTORS, excluded_appids_from_document,
)

EXCLUSION_PATH = Path(__file__).resolve().parents[2] / "data" / "steam_adult_exclusion.json"


def excluded_appids(
    path: Path | None = None, *,
    excluded_descriptors: frozenset[int] = EXCLUDED_DESCRIPTORS,
) -> set[int]:
    """Keep missing-file and malformed-JSON errors visible to every consumer.

    The default ledger is looked up when called, not when imported. Jobs read
    the copy hydrated from the database into data/; offline tests point
    EXCLUSION_PATH at their fixture instead of a copy tracked in Git.
    """
    path = EXCLUSION_PATH if path is None else path
    if not path.is_file():
        raise RuntimeError(f"Steam adult exclusion ledger missing: {path}")
    doc = json.loads(path.read_text(encoding="utf-8"))
    return excluded_appids_from_document(doc, excluded_descriptors=excluded_descriptors)
