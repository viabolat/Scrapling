"""Shared file-backed JSON persistence helpers.

Used by every component that keeps small pieces of state as JSON files on
disk (TierCache, JobStore, the storage-failure dump) so the
read-with-fallback / mkdir-then-write pattern lives in one place.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, default=str))
