"""Component 4 — validation layer, runs before anything is stored.

Per-field type/shape checks driven by the config's `type` tags. A failed
check never discards the row and never lets it pass silently: the row is
kept with needs_review=True and an explicit reason.

Rows fetched via Tier 2/3 are additionally flagged lower-confidence by
default, since stealth/browser-rendered pages are more prone to partial
loads or challenge-page false positives.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Callable, Optional
from urllib.parse import urlparse

from .config_loader import FieldConfig, SiteConfig
from .models import ScrapedItem, TIER_HTTP

# e.g. "$1,299.99", "1299", "€ 12,50", "1.299,00 kr"
_PRICE_RE = re.compile(r"^[^\d\-+]{0,4}[-+]?\d{1,3}(?:[.,\s]\d{3})*(?:[.,]\d{1,4})?\s*[^\d]{0,6}$")
_INT_RE = re.compile(r"^[-+]?\d+$")
_NUMBER_RE = re.compile(r"^[-+]?\d+(?:[.,]\d+)?$")

_DATE_FORMATS = (
    "%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y", "%m/%d/%Y",
    "%d-%m-%Y", "%d.%m.%Y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y",
)


def _check_price(value: str, _: FieldConfig) -> Optional[str]:
    if not _PRICE_RE.match(value.strip()):
        return f"does not look like a price/currency value: {value!r}"
    return None


def _check_url(value: str, _: FieldConfig) -> Optional[str]:
    parsed = urlparse(value.strip())
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return None
    if not parsed.scheme and (value.startswith("/") or parsed.path):
        return None  # relative URL — acceptable, resolvable against the page
    return f"not a valid URL: {value!r}"


def _check_date(value: str, _: FieldConfig) -> Optional[str]:
    cleaned = value.strip()
    try:
        datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return None
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            datetime.strptime(cleaned, fmt)
            return None
        except ValueError:
            continue
    return f"not a parseable date: {value!r}"


def _check_int(value: str, _: FieldConfig) -> Optional[str]:
    if not _INT_RE.match(value.strip()):
        return f"not an integer: {value!r}"
    return None


def _check_number(value: str, _: FieldConfig) -> Optional[str]:
    if not _NUMBER_RE.match(value.strip()):
        return f"not numeric: {value!r}"
    return None


def _check_regex(value: str, fconf: FieldConfig) -> Optional[str]:
    if fconf.pattern and not re.search(fconf.pattern, value):
        return f"does not match pattern {fconf.pattern!r}: {value!r}"
    return None


def _check_text(value: str, _: FieldConfig) -> Optional[str]:
    if not value.strip():
        return "empty text value"
    return None


_CHECKS: dict[str, Callable[[str, FieldConfig], Optional[str]]] = {
    "price": _check_price,
    "url": _check_url,
    "date": _check_date,
    "int": _check_int,
    "number": _check_number,
    "regex": _check_regex,
    "text": _check_text,
}


def validate_item(item: ScrapedItem, site_config: SiteConfig) -> ScrapedItem:
    """Apply field checks; mutate needs_review/review_reason. Never drops the item."""
    reasons: list[str] = []

    for fconf in site_config.fields:
        value = item.data.get(fconf.name)
        if value is None:
            if fconf.required:
                reasons.append(f"required field '{fconf.name}' is missing")
            continue
        check = _CHECKS.get(fconf.type, _check_text)
        try:
            error = check(str(value), fconf)
        except Exception as exc:  # a validator bug must not kill the pipeline
            error = f"validator error: {exc}"
        if error:
            reasons.append(f"field '{fconf.name}': {error}")

    if item.fetch_tier_used != TIER_HTTP:
        reasons.append(
            f"fetched via tier '{item.fetch_tier_used}' — lower confidence by default "
            "(stealth/browser pages are prone to partial loads)"
        )

    if reasons:
        item.needs_review = True
        item.review_reason = "; ".join(reasons)
    return item


def validate_items(items: list[ScrapedItem], site_config: SiteConfig) -> list[ScrapedItem]:
    return [validate_item(item, site_config) for item in items]
