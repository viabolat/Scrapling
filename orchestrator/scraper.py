"""Component 3 — scrape execution via Scrapling's Spider.

OrchestratorSpider builds start_urls from domain + page count and routes
every request through the tiered fetch strategy: each tier is a scrapling
session ("http" / "stealth" / "browser"), a Request's `sid` *is* its tier,
and escalation happens through the Spider engine's own blocked-request
retry hooks — `is_blocked()` detects the block signal, and
`retry_blocked_request()` re-routes the request to the next tier's session.
"""

from __future__ import annotations

from typing import Any, AsyncGenerator, Dict, Optional
from urllib.parse import urlparse

from scrapling.spiders import Request, Spider

from . import fetch_tiers
from .config_loader import FieldConfig, SiteConfig
from .fetch_tiers import EscalationBudget, TierCache, detect_block, next_tier
from .models import JobParams, JobStats, TIER_HTTP, utcnow
from .settings import Settings


def _adaptive_query(query_fn, selector: str):
    """Query with a fallback: try `auto_save=True` first (keeps the adaptive
    storage fresh); on a miss, retry with `adaptive=True` so a previously
    saved element/container can be relocated after a DOM change.

    Returns (result, healed) — healed is True only when the adaptive retry
    is what found it.
    """
    found = query_fn(selector, auto_save=True)
    healed = False
    if not found:
        found = query_fn(selector, adaptive=True)
        healed = bool(found)
    return found, healed


class OrchestratorSpider(Spider):
    name = "orchestrator"
    max_blocked_retries = 3  # enough headroom for http -> stealth -> browser

    def __init__(
        self,
        params: JobParams,
        site_config: SiteConfig,
        settings: Settings,
        start_tier: str,
        tier_cache: TierCache,
    ):
        self._params = params
        self._site = site_config
        self._settings = settings
        self._start_tier = start_tier
        self._tier_cache = tier_cache
        self.job_stats = JobStats()

        self.start_urls = site_config.build_start_urls(params.domain, params.pages)
        host = urlparse(self.start_urls[0]).netloc
        self.allowed_domains = {host, host.removeprefix("www."), f"www.{host.removeprefix('www.')}"}

        self.robots_txt_obey = site_config.robots_txt_obey
        self.concurrent_requests = site_config.concurrent_requests or settings.concurrent_requests
        self.download_delay = (
            site_config.download_delay if site_config.download_delay is not None else settings.download_delay
        )

        self._budget = EscalationBudget(settings.tier_escalation_budget)
        super().__init__()

    # ---- tier routing -------------------------------------------------

    def configure_sessions(self, manager) -> None:
        sessions = fetch_tiers.build_sessions(self._settings)
        # Tier 1 is the default; browser tiers are lazy so they only start
        # (and only pay browser launch cost) if a request actually reaches them.
        manager.add(fetch_tiers.TIER_HTTP, sessions[fetch_tiers.TIER_HTTP], default=True)
        manager.add(fetch_tiers.TIER_STEALTH, sessions[fetch_tiers.TIER_STEALTH], lazy=True)
        manager.add(fetch_tiers.TIER_BROWSER, sessions[fetch_tiers.TIER_BROWSER], lazy=True)

    async def start_requests(self) -> AsyncGenerator[Request, None]:
        for url in self.start_urls:
            self.job_stats.pages_attempted += 1
            yield Request(url, sid=self._start_tier)

    async def is_blocked(self, response) -> bool:
        reason = detect_block(response, self._site.expect_selector)
        if reason:
            self.job_stats.blocks_encountered += 1
            url = getattr(response.request, "url", response.url)
            self.logger.warning(f"Block signal on {url}: {reason}")
            # Stash the reason for retry_blocked_request / final reporting.
            if response.request is not None:
                response.request.meta["block_reason"] = reason
            return True
        return False

    async def retry_blocked_request(self, request: Request, response) -> Request:
        current = request.sid or TIER_HTTP
        target = next_tier(current)
        reason = request.meta.get("block_reason", f"HTTP {response.status}")

        if target is None:
            self.job_stats.failure_reason = (
                f"blocked at highest tier ({current}) on {request.url}: {reason}"
            )
            self.logger.error(self.job_stats.failure_reason)
            return request  # engine's retry cap will fail it — no infinite retries

        if not self._budget.try_consume():
            self.job_stats.escalation_budget_exhausted = True
            self.job_stats.failure_reason = (
                f"Tier 2/3 escalation budget ({self._budget.limit}) exhausted; "
                f"{request.url} stayed on tier '{current}' while blocked: {reason}"
            )
            self.logger.error(self.job_stats.failure_reason)
            return request

        self.job_stats.escalations.append(
            {"url": request.url, "from": current, "to": target, "reason": reason}
        )
        self.logger.info(f"Escalating {request.url}: {current} -> {target} ({reason})")
        request.sid = target
        return request

    # ---- extraction ---------------------------------------------------

    def _extract_field(self, element, fconf: FieldConfig, url: str) -> tuple[Optional[str], bool]:
        """Extract one field. Returns (value, healed). Never raises.

        Strategy: plain lookup with auto_save=True first (keeps the adaptive
        storage fresh); if the selector finds nothing, retry with
        adaptive=True so a previously-saved element can be relocated after
        a DOM change. Finding it only via adaptive counts as "healed".
        """
        found, healed = _adaptive_query(element.css_first, fconf.selector)
        if not found:
            return None, False

        if fconf.attr:
            value = found.attrib.get(fconf.attr)
        else:
            value = found.text
        value = str(value).strip() if value is not None else None
        return value, healed

    def _extract_item(self, element, url: str) -> Dict[str, Any]:
        data: Dict[str, Any] = {}
        for fconf in self._site.fields:
            try:
                value, healed = self._extract_field(element, fconf, url)
            except Exception as exc:  # a broken selector must never crash the job
                self.logger.warning(f"Selector for field '{fconf.name}' broke on {url}: {exc}")
                self.job_stats.fields_failed.append({"url": url, "field": fconf.name, "error": str(exc)})
                continue
            if value is None:
                self.job_stats.fields_failed.append(
                    {"url": url, "field": fconf.name, "error": f"selector {fconf.selector!r} matched nothing"}
                )
                continue
            if healed:
                self.job_stats.fields_healed.append({"url": url, "field": fconf.name})
            data[fconf.name] = value
        return data

    async def parse(self, response) -> AsyncGenerator[Dict[str, Any] | Request | None, None]:
        url = response.url
        tier = (response.request.sid if response.request is not None else None) or self._start_tier
        self.job_stats.tier_per_page[url] = tier
        self.job_stats.pages_succeeded += 1
        # Remember the tier that actually worked for this domain.
        self._tier_cache.set(self._params.domain, tier)

        if self._site.item_selector:
            try:
                found, item_healed = _adaptive_query(response.css, self._site.item_selector)
                containers = list(found)
                if item_healed:
                    self.job_stats.fields_healed.append({"url": url, "field": "<item_selector>"})
            except Exception as exc:
                self.logger.error(f"item_selector broke on {url}: {exc}")
                self.job_stats.fields_failed.append(
                    {"url": url, "field": "<item_selector>", "error": str(exc)}
                )
                containers = []
        else:
            containers = [response]

        for container in containers:
            data = self._extract_item(container, url)
            if not data:
                continue
            self.job_stats.items_extracted += 1
            yield {
                "url": url,
                "domain": self._params.domain,
                "fetch_tier_used": tier,
                "scraped_at": utcnow(),
                "data": data,
            }


def run_spider(
    params: JobParams,
    site_config: SiteConfig,
    settings: Settings,
    tier_cache: TierCache,
):
    """Build and run the spider synchronously. Returns (items, JobStats, CrawlResult)."""
    start_tier = fetch_tiers.resolve_start_tier(
        params.fetch_tier, params.domain, tier_cache, site_config.requires_js
    )
    if start_tier != TIER_HTTP and params.fetch_tier == "auto":
        source = "requires_js flag" if site_config.requires_js else "cached working tier"
        print(f"[orchestrator] starting at tier '{start_tier}' ({source})")

    spider = OrchestratorSpider(params, site_config, settings, start_tier, tier_cache)
    result = spider.start()

    stats = spider.job_stats
    stats.robots_skipped = result.stats.robots_disallowed_count
    return list(result.items), stats, result
