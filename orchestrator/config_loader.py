"""Site selector configs: human-editable YAML, one file per site.

A config describes how to build page URLs for a domain, which selector
finds items on a page, and how to extract + validate each field.

Example (configs/example.yaml):

    name: example
    start_url_template: "https://{domain}/products?page={page}"
    item_selector: "div.product"
    expect_selector: "div.product"     # used for block detection (empty page heuristic)
    requires_js: false                 # true -> confirmed JS-driven site, starts at Tier 3
    robots_txt_obey: true
    fields:
      title:
        selector: "h2 a"
        type: text
      price:
        selector: ".price"
        type: price
      link:
        selector: "h2 a"
        attr: href
        type: url
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Optional

import yaml

VALID_FIELD_TYPES = {"text", "price", "url", "date", "int", "number", "regex"}


class ConfigError(Exception):
    """Raised when a site config file is missing or malformed."""


@dataclass
class FieldConfig:
    name: str
    selector: str
    type: str = "text"
    attr: Optional[str] = None  # extract this attribute instead of text
    required: bool = False
    pattern: Optional[str] = None  # only for type: regex


@dataclass
class SiteConfig:
    name: str
    start_url_template: str
    fields: list[FieldConfig]
    item_selector: Optional[str] = None  # None -> one item per page
    expect_selector: Optional[str] = None
    requires_js: bool = False
    robots_txt_obey: bool = True
    concurrent_requests: Optional[int] = None
    download_delay: Optional[float] = None
    extra: dict = field(default_factory=dict)

    def build_start_urls(self, domain: str, pages: int) -> list[str]:
        return [self.start_url_template.format(domain=domain, page=page) for page in range(1, pages + 1)]


def load_site_config(config_name: str, config_dir: Path) -> SiteConfig:
    """Load and validate a YAML site config by name or path."""
    path = Path(config_name)
    if not path.is_file():
        candidates = [
            config_dir / config_name,
            config_dir / f"{config_name}.yaml",
            config_dir / f"{config_name}.yml",
        ]
        path = next((c for c in candidates if c.is_file()), None)  # type: ignore[assignment]
        if path is None:
            raise ConfigError(
                f"Config {config_name!r} not found in {config_dir} (tried .yaml/.yml suffixes)"
            )

    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a YAML mapping at the top level")

    for key in ("start_url_template", "fields"):
        if key not in raw:
            raise ConfigError(f"{path} is missing required key {key!r}")
    if "{page}" not in raw["start_url_template"]:
        raise ConfigError(f"{path}: start_url_template must contain a {{page}} placeholder")

    fields: list[FieldConfig] = []
    raw_fields = raw["fields"]
    if not isinstance(raw_fields, dict) or not raw_fields:
        raise ConfigError(f"{path}: 'fields' must be a non-empty mapping of field name -> spec")
    for fname, spec in raw_fields.items():
        if isinstance(spec, str):  # shorthand: field: "css selector"
            spec = {"selector": spec}
        if not isinstance(spec, dict) or "selector" not in spec:
            raise ConfigError(f"{path}: field {fname!r} needs at least a 'selector'")
        ftype = spec.get("type", "text")
        if ftype not in VALID_FIELD_TYPES:
            raise ConfigError(
                f"{path}: field {fname!r} has unknown type {ftype!r} (valid: {sorted(VALID_FIELD_TYPES)})"
            )
        if ftype == "regex" and not spec.get("pattern"):
            raise ConfigError(f"{path}: field {fname!r} with type 'regex' needs a 'pattern'")
        fields.append(
            FieldConfig(
                name=fname,
                selector=spec["selector"],
                type=ftype,
                attr=spec.get("attr"),
                required=bool(spec.get("required", False)),
                pattern=spec.get("pattern"),
            )
        )

    known = {f.name for f in fields(SiteConfig)} - {"extra"}
    return SiteConfig(
        name=raw.get("name", path.stem),
        start_url_template=raw["start_url_template"],
        fields=fields,
        item_selector=raw.get("item_selector"),
        expect_selector=raw.get("expect_selector", raw.get("item_selector")),
        requires_js=bool(raw.get("requires_js", False)),
        robots_txt_obey=bool(raw.get("robots_txt_obey", True)),
        concurrent_requests=raw.get("concurrent_requests"),
        download_delay=raw.get("download_delay"),
        extra={k: v for k, v in raw.items() if k not in known},
    )
