"""Component 5a — Supabase storage.

Rows land in the staging table `scraped_items_pending` first. A generated
`url_hash` column (sha256 of domain|url) with a unique index prevents
duplicate storage on re-runs. Approve/reject moves (or removes) rows via
SQL functions defined in migrations/001_scraped_items.sql, so the move to
the final `scraped_items` table is atomic.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Optional

from ._fileutil import write_json
from .models import ScrapedItem
from .settings import Settings


class StorageError(Exception):
    pass


def _client(settings: Settings):
    if not settings.supabase_url or not settings.supabase_key:
        raise StorageError(
            "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY (or SUPABASE_KEY) must be set"
        )
    try:
        from supabase import create_client
    except ImportError as exc:
        raise StorageError("The 'supabase' package is not installed (pip install supabase)") from exc
    return create_client(settings.supabase_url, settings.supabase_key)


def store_items(
    items: list[ScrapedItem], job_id: str, settings: Settings
) -> tuple[int, int]:
    """Insert items into scraped_items_pending, skipping duplicates.

    Returns (stored_count, duplicate_count).
    """
    if not items:
        return 0, 0

    client = _client(settings)
    rows = []
    for item in items:
        row = asdict(item)
        row["job_id"] = job_id
        rows.append(row)

    # ignore_duplicates: an existing (domain, url) hash means we already
    # have this row from a previous run — skip, don't overwrite.
    result = (
        client.table("scraped_items_pending")
        .upsert(rows, on_conflict="url_hash", ignore_duplicates=True)
        .execute()
    )
    stored = len(result.data or [])
    return stored, len(rows) - stored


def store_items_safely(
    items: list[ScrapedItem], job_id: str, settings: Settings
) -> tuple[int, int, Optional[str]]:
    """store_items(), but on StorageError dumps items to
    <state_dir>/unstored/<job_id>.json instead of losing the scrape result.

    Returns (stored_count, duplicate_count, failure_reason or None).
    """
    try:
        stored, duplicate = store_items(items, job_id, settings)
        return stored, duplicate, None
    except StorageError as exc:
        dump = settings.state_dir / "unstored" / f"{job_id}.json"
        write_json(dump, [asdict(item) for item in items])
        return 0, 0, f"storage failed: {exc} (items dumped to {dump})"


def approve_items(
    settings: Settings,
    item_ids: Optional[list[str]] = None,
    job_id: Optional[str] = None,
) -> int:
    """Move pending rows to the final `scraped_items` table (atomic, via RPC).

    Pass explicit item ids, or a job_id to approve everything from that job.
    """
    client = _client(settings)
    if item_ids:
        result = client.rpc("approve_pending_items", {"item_ids": item_ids}).execute()
    elif job_id:
        result = client.rpc("approve_pending_items_by_job", {"p_job_id": job_id}).execute()
    else:
        raise StorageError("approve_items needs item_ids or job_id")
    return int(result.data or 0)


def reject_items(
    settings: Settings,
    item_ids: Optional[list[str]] = None,
    job_id: Optional[str] = None,
) -> int:
    """Delete pending rows (rejected — they never reach production data)."""
    client = _client(settings)
    query = client.table("scraped_items_pending").delete()
    if item_ids:
        query = query.in_("id", item_ids)
    elif job_id:
        query = query.eq("job_id", job_id)
    else:
        raise StorageError("reject_items needs item_ids or job_id")
    result = query.execute()
    return len(result.data or [])


def list_pending(settings: Settings, job_id: Optional[str] = None, limit: int = 100) -> list[dict]:
    client = _client(settings)
    query = client.table("scraped_items_pending").select("*").order("created_at", desc=True).limit(limit)
    if job_id:
        query = query.eq("job_id", job_id)
    return (query.execute()).data or []
