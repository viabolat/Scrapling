"""Job lifecycle: registry + the end-to-end pipeline.

run_job() is deliberately synchronous — it is executed either directly by
the CLI or inside FastAPI's BackgroundTasks threadpool (no Celery/Redis).
Every stage is wrapped so no exception can crash a job silently: any
failure lands in the job record, the log, and the notification email.
"""

from __future__ import annotations

import logging
import traceback
from typing import Optional

from . import notify, storage, validation
from ._fileutil import read_json, write_json
from .config_loader import ConfigError, load_site_config
from .fetch_tiers import TierCache
from .models import JobParams, JobRecord, JobStats, ScrapedItem, utcnow
from .settings import Settings

logger = logging.getLogger("orchestrator.runner")


class JobStore:
    """File-backed job registry (state_dir/jobs/<job_id>.json) so CLI and
    API processes can both read job status without a shared broker."""

    def __init__(self, settings: Settings):
        self._dir = settings.state_dir / "jobs"

    def save(self, record: JobRecord) -> None:
        write_json(self._dir / f"{record.params.job_id}.json", record.to_dict())

    def get(self, job_id: str) -> Optional[dict]:
        return read_json(self._dir / f"{job_id}.json", None)

    def list(self, limit: int = 50) -> list[dict]:
        if not self._dir.is_dir():
            return []
        files = sorted(self._dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        return [job for job in (self.get(p.stem) for p in files[:limit]) if job]


def run_job(params: JobParams, settings: Optional[Settings] = None) -> JobRecord:
    """Execute the full pipeline: fetch -> extract -> validate -> store -> notify."""
    settings = settings or Settings.load()
    store = JobStore(settings)
    record = JobRecord(params=params, status="running")
    store.save(record)

    stats = JobStats()
    status = "failed"
    try:
        site_config = load_site_config(params.config_name, settings.config_dir)

        # Import here so config errors surface before any heavy scrapling import.
        from .scraper import run_spider

        raw_items, stats, _crawl_result = run_spider(
            params, site_config, settings, TierCache(settings.state_dir)
        )

        items = [
            ScrapedItem(
                url=item["url"],
                domain=item["domain"],
                fetch_tier_used=item["fetch_tier_used"],
                scraped_at=item["scraped_at"],
                data=item["data"],
            )
            for item in raw_items
        ]
        items = validation.validate_items(items, site_config)
        stats.items_needs_review = sum(1 for item in items if item.needs_review)

        stats.items_stored, stats.items_duplicate, storage_failure = storage.store_items_safely(
            items, params.job_id, settings
        )
        if storage_failure:
            stats.failure_reason = storage_failure
            logger.error(storage_failure)

        if stats.failure_reason:
            status = "completed_with_errors"
        else:
            status = "completed"
    except ConfigError as exc:
        record.error = f"config error: {exc}"
        stats.failure_reason = record.error
        logger.error(record.error)
    except Exception as exc:
        record.error = f"{type(exc).__name__}: {exc}"
        stats.failure_reason = record.error
        logger.error("Job %s crashed: %s\n%s", params.job_id, exc, traceback.format_exc())

    record.status = status
    record.finished_at = utcnow()
    record.stats = stats.to_dict()
    store.save(record)

    notify.send_job_summary(params, stats, status, settings)
    return record
