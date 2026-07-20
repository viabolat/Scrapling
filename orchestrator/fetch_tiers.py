"""Component 2 — tiered fetch escalation policy.

Tiers (escalation order, lazy — Tier 1 is always tried first unless the
per-domain cache or an explicit override says otherwise):

  Tier 1 "http"    -> scrapling FetcherSession      (plain HTTP + TLS impersonation)
  Tier 2 "stealth" -> scrapling AsyncStealthySession (solve_cloudflare=True)
  Tier 3 "browser" -> scrapling AsyncDynamicSession  (full Playwright control)

This module owns:
  * block-signal detection (status codes, challenge markers, empty-content heuristic)
  * the escalation decision + per-job Tier 2/3 budget
  * the per-domain "working tier" cache so repeat runs skip straight to what worked
  * building the three scrapling sessions (with optional ProxyRotator for Tier 2/3)
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Optional, TYPE_CHECKING

from ._fileutil import read_json, write_json
from .models import TIER_AUTO, TIER_BROWSER, TIER_HTTP, TIER_ORDER, TIER_STEALTH, utcnow
from .settings import Settings

if TYPE_CHECKING:
    from scrapling.engines.toolbelt.custom import Response

# HTTP statuses treated as a confirmed block signal.
BLOCK_STATUSES = {403, 429, 503}

# Markers of anti-bot challenge pages (Cloudflare Turnstile/Interstitial,
# DataDome, PerimeterX, DDoS-Guard, generic CAPTCHA walls).
_CHALLENGE_MARKERS = re.compile(
    r"cf-turnstile|challenge-platform|challenges\.cloudflare\.com|just a moment"
    r"|attention required|ddos-guard|datadome|perimeterx|_pxhd|px-captcha"
    r"|g-recaptcha|h-captcha|verify you are human",
    re.IGNORECASE,
)

# Below this many bytes, a page with no expected content counts as "unexpectedly empty".
_EMPTY_BODY_THRESHOLD = 2048


def detect_block(response: "Response", expect_selector: Optional[str]) -> Optional[str]:
    """Return a human-readable block reason, or None if the response looks fine."""
    if response.status in BLOCK_STATUSES:
        return f"HTTP {response.status}"

    try:
        body = response.body if isinstance(response.body, str) else response.body.decode("utf-8", "ignore")
    except Exception:
        body = ""

    if _CHALLENGE_MARKERS.search(body[:20000]):
        return "anti-bot challenge page detected"

    if expect_selector:
        try:
            # Plain (non-adaptive) probe on purpose: a challenge page must not
            # trigger adaptive relocation or pollute the adaptive storage.
            found = response.css(expect_selector)
        except Exception:
            found = None
        if not found and len(body) < _EMPTY_BODY_THRESHOLD:
            return f"unexpectedly empty content (no {expect_selector!r}, body {len(body)}B)"

    return None


def next_tier(current: str) -> Optional[str]:
    """The tier to escalate to after `current`, or None at the ceiling."""
    try:
        idx = TIER_ORDER.index(current)
    except ValueError:
        return None
    return TIER_ORDER[idx + 1] if idx + 1 < len(TIER_ORDER) else None


class EscalationBudget:
    """Per-job cap on Tier 2/3 usage — cost/time control.

    Each escalation *to* Tier 2 or 3 consumes one unit. When exhausted,
    escalation stops and the blocked pages fail with a recorded reason
    instead of retrying indefinitely.
    """

    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0
        self._lock = threading.Lock()

    def try_consume(self) -> bool:
        with self._lock:
            if self.used >= self.limit:
                return False
            self.used += 1
            return True

    @property
    def exhausted(self) -> bool:
        return self.used >= self.limit


class TierCache:
    """Persists the working tier per domain (JSON file) so repeat scrapes of
    the same site skip straight to the tier that worked last time."""

    def __init__(self, state_dir: Path):
        self._path = state_dir / "tier_cache.json"
        self._lock = threading.Lock()

    def _read(self) -> dict:
        return read_json(self._path, {})

    def get(self, domain: str) -> Optional[str]:
        entry = self._read().get(domain)
        tier = entry.get("tier") if isinstance(entry, dict) else None
        return tier if tier in TIER_ORDER else None

    def set(self, domain: str, tier: str) -> None:
        if tier not in TIER_ORDER:
            return
        with self._lock:
            data = self._read()
            existing = data.get(domain)
            if isinstance(existing, dict) and existing.get("tier") == tier:
                return  # already the recorded working tier — skip the write
            data[domain] = {"tier": tier, "updated_at": utcnow()}
            write_json(self._path, data)


def resolve_start_tier(
    override: str,
    domain: str,
    cache: TierCache,
    requires_js: bool,
) -> str:
    """Pick the tier the job starts on. Lazy by design: Tier 1 unless the
    user overrode it, the site is confirmed JS-driven, or the cache knows
    a higher tier was needed last time."""
    if override != TIER_AUTO:
        return override
    if requires_js:
        # Confirmed JS-driven interaction (e.g. click pagination) — the one
        # case where jumping to Tier 3 is correct, per design.
        return TIER_BROWSER
    return cache.get(domain) or TIER_HTTP


def build_proxy_rotator(settings: Settings):
    """Config-driven ProxyRotator for Tier 2/3, or None if no proxies configured."""
    if not settings.proxies:
        return None
    from scrapling.fetchers import ProxyRotator

    return ProxyRotator(settings.proxies)


def build_sessions(settings: Settings, adaptive_storage_args: Optional[dict] = None) -> dict:
    """Create the three scrapling sessions keyed by tier id.

    Tier 2/3 sessions are created here but only *started* lazily by the
    spider's SessionManager (lazy=True), so an unprotected site never pays
    browser startup cost.
    """
    from scrapling.fetchers import AsyncDynamicSession, AsyncStealthySession, FetcherSession

    # adaptive=True at the Selector level so css(..., adaptive=..., auto_save=...)
    # is honored on every response, per the adaptive-selectors requirement.
    selector_config = {"adaptive": True}
    if adaptive_storage_args:
        selector_config["storage_args"] = adaptive_storage_args

    rotator = build_proxy_rotator(settings)
    proxy_kwargs = {"proxy_rotator": rotator} if rotator else {}

    return {
        TIER_HTTP: FetcherSession(selector_config=selector_config),
        TIER_STEALTH: AsyncStealthySession(
            headless=True,
            solve_cloudflare=True,
            selector_config=selector_config,
            **proxy_kwargs,
        ),
        TIER_BROWSER: AsyncDynamicSession(
            headless=True,
            network_idle=True,
            selector_config=selector_config,
            **proxy_kwargs,
        ),
    }
