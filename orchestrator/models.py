"""Shared dataclasses: job parameters, per-job stats, and job records."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Optional

# Fetch tiers, in escalation order. Values double as SessionManager session ids.
TIER_HTTP = "http"
TIER_STEALTH = "stealth"
TIER_BROWSER = "browser"
TIER_ORDER = [TIER_HTTP, TIER_STEALTH, TIER_BROWSER]
TIER_AUTO = "auto"


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class JobParams:
    domain: str
    pages: int
    config_name: str
    fetch_tier: str = TIER_AUTO  # auto | http | stealth | browser
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


@dataclass
class JobStats:
    pages_attempted: int = 0
    pages_succeeded: int = 0
    tier_per_page: dict[str, str] = field(default_factory=dict)  # url -> tier
    escalations: list[dict[str, str]] = field(default_factory=list)  # {url, from, to, reason}
    blocks_encountered: int = 0
    robots_skipped: int = 0
    fields_healed: list[dict[str, str]] = field(default_factory=list)  # {url, field}
    fields_failed: list[dict[str, str]] = field(default_factory=list)  # {url, field, error}
    items_extracted: int = 0
    items_stored: int = 0
    items_duplicate: int = 0
    items_needs_review: int = 0
    escalation_budget_exhausted: bool = False
    failure_reason: Optional[str] = None

    @property
    def tiers_used(self) -> list[str]:
        return sorted(set(self.tier_per_page.values()), key=lambda t: TIER_ORDER.index(t) if t in TIER_ORDER else 99)

    @property
    def escalated(self) -> bool:
        return bool(self.escalations)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["tiers_used"] = self.tiers_used
        d["escalated"] = self.escalated
        return d


@dataclass
class JobRecord:
    params: JobParams
    status: str = "queued"  # queued | running | completed | failed
    created_at: str = field(default_factory=utcnow)
    finished_at: Optional[str] = None
    stats: Optional[dict[str, Any]] = None
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.params.job_id,
            "status": self.status,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "params": asdict(self.params),
            "stats": self.stats,
            "error": self.error,
        }


@dataclass
class ScrapedItem:
    """One extracted row, pre-validation."""

    url: str
    domain: str
    fetch_tier_used: str
    scraped_at: str
    data: dict[str, Any]
    needs_review: bool = False
    review_reason: Optional[str] = None
