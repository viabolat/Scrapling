"""Environment-driven settings for the orchestrator.

Everything configurable lives here — no secrets or proxy lists are ever
hardcoded. All values come from environment variables (Render env groups
work out of the box) with sane local defaults.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

_PACKAGE_DIR = Path(__file__).resolve().parent


def _env_list(name: str) -> list[str]:
    raw = os.environ.get(name, "").strip()
    return [p.strip() for p in raw.split(",") if p.strip()]


@dataclass
class Settings:
    # Supabase
    supabase_url: str = ""
    supabase_key: str = ""

    # Resend
    resend_api_key: str = ""
    notify_email_to: str = ""
    notify_email_from: str = "scraper@notifications.local"

    # Proxies (optional, used by Tier 2/3 only). Either a comma-separated
    # env var or a newline-separated file — never hardcoded.
    proxies: list[str] = field(default_factory=list)

    # Per-job cap on how many pages may run on Tier 2/3 combined.
    # Once exhausted, blocked pages fail with a reason instead of escalating.
    tier_escalation_budget: int = 10

    # Directories
    config_dir: Path = _PACKAGE_DIR / "configs"
    state_dir: Path = _PACKAGE_DIR / ".state"

    # Crawl politeness defaults (per-site YAML can override)
    concurrent_requests: int = 4
    download_delay: float = 0.5

    @classmethod
    def load(cls) -> "Settings":
        proxies = _env_list("ORCHESTRATOR_PROXIES")
        proxy_file = os.environ.get("ORCHESTRATOR_PROXY_FILE", "").strip()
        if not proxies and proxy_file and Path(proxy_file).is_file():
            proxies = [
                line.strip()
                for line in Path(proxy_file).read_text().splitlines()
                if line.strip() and not line.startswith("#")
            ]

        return cls(
            supabase_url=os.environ.get("SUPABASE_URL", ""),
            supabase_key=os.environ.get("SUPABASE_SERVICE_ROLE_KEY", os.environ.get("SUPABASE_KEY", "")),
            resend_api_key=os.environ.get("RESEND_API_KEY", ""),
            notify_email_to=os.environ.get("NOTIFY_EMAIL_TO", ""),
            notify_email_from=os.environ.get("NOTIFY_EMAIL_FROM", "scraper@notifications.local"),
            proxies=proxies,
            tier_escalation_budget=int(os.environ.get("ORCHESTRATOR_TIER_BUDGET", "10")),
            config_dir=Path(os.environ.get("ORCHESTRATOR_CONFIG_DIR", str(_PACKAGE_DIR / "configs"))),
            state_dir=Path(os.environ.get("ORCHESTRATOR_STATE_DIR", str(_PACKAGE_DIR / ".state"))),
            concurrent_requests=int(os.environ.get("ORCHESTRATOR_CONCURRENCY", "4")),
            download_delay=float(os.environ.get("ORCHESTRATOR_DOWNLOAD_DELAY", "0.5")),
        )
