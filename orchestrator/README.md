# Scrapling Orchestrator

An orchestration layer around this Scrapling fork: trigger scoped scrape jobs
via CLI or HTTP, escalate the fetch strategy automatically when a site turns
out to be protected, validate results into a review queue before they reach
production data, and get an email summary on completion.

**Isolation:** everything lives under this top-level `orchestrator/` directory.
Nothing inside the `scrapling/` package is modified — only its public API is
imported — so the fork stays cleanly mergeable with upstream.

```
orchestrator/
├── trigger.py         # Component 1 — CLI + FastAPI job trigger (returns job_id immediately)
├── fetch_tiers.py     # Component 2 — tier definitions, block detection, escalation policy,
│                      #   per-domain working-tier cache, ProxyRotator wiring
├── scraper.py         # Component 3 — OrchestratorSpider (Scrapling Spider subclass)
├── validation.py      # Component 4 — per-field type/shape checks → needs_review flags
├── storage.py         # Component 5a — Supabase staging table + approve/reject
├── notify.py          # Component 5b — Resend job-completion email
├── runner.py          # job lifecycle: pipeline glue + file-backed job registry
├── config_loader.py   # YAML site-config loading/validation
├── settings.py        # env-driven settings (no hardcoded secrets/proxies)
├── models.py          # shared dataclasses (JobParams, JobStats, ScrapedItem)
├── configs/           # one human-editable YAML per site
├── migrations/        # Supabase SQL (tables + atomic approve functions)
└── .state/            # runtime state: job records, tier cache (gitignore-able)
```

## Quick start

```bash
pip install -r orchestrator/requirements.txt   # on top of scrapling[all]
# Run migrations/001_scraped_items.sql in the Supabase SQL editor first.

# CLI
python -m orchestrator run --domain books.toscrape.com --pages 2 --config example
python -m orchestrator status <job_id>
python -m orchestrator jobs

# API (Render web service): POST /jobs returns {"job_id": ...} immediately,
# the scrape runs as a FastAPI BackgroundTask.
python -m orchestrator serve --port 8000
curl -X POST localhost:8000/jobs -H 'content-type: application/json' \
  -d '{"domain": "books.toscrape.com", "pages": 2, "config": "example"}'
```

### Environment variables

| Variable | Purpose |
|---|---|
| `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` | Supabase project + service key |
| `RESEND_API_KEY`, `NOTIFY_EMAIL_TO`, `NOTIFY_EMAIL_FROM` | Completion emails (falls back to logging if unset) |
| `ORCHESTRATOR_PROXIES` | Optional comma-separated proxy URLs for Tier 2/3 |
| `ORCHESTRATOR_PROXY_FILE` | Alternative: newline-separated proxy list file |
| `ORCHESTRATOR_TIER_BUDGET` | Per-job cap on Tier 2/3 escalations (default 10) |
| `ORCHESTRATOR_CONCURRENCY`, `ORCHESTRATOR_DOWNLOAD_DELAY` | Politeness defaults |
| `ORCHESTRATOR_CONFIG_DIR`, `ORCHESTRATOR_STATE_DIR` | Override default directories |

## How tier escalation works

Every request is routed to one of three Scrapling sessions, in strict
escalation order:

| Tier | Session | Cost | When |
|---|---|---|---|
| 1 `http` | `FetcherSession` (TLS impersonation) | cheapest | **always tried first** |
| 2 `stealth` | `AsyncStealthySession(solve_cloudflare=True)` | browser | only on a confirmed block signal |
| 3 `browser` | `AsyncDynamicSession` (full Playwright) | heaviest | only if Tier 2 also fails, or the site is flagged `requires_js` |

Escalation is **lazy** and hooks into the Spider engine's blocked-request
retry cycle:

1. Every response passes through `is_blocked()`, which checks for a
   *confirmed block signal*: HTTP 403/429/503, anti-bot challenge markers
   (Cloudflare Turnstile/Interstitial, DataDome, PerimeterX, hCaptcha, …),
   or an unexpectedly empty page (the config's `expect_selector` matches
   nothing **and** the body is tiny).
2. On a block, `retry_blocked_request()` re-issues the same request with the
   next tier's session id. Tier 2/3 sessions are registered `lazy`, so an
   unprotected site never pays browser startup cost.
3. Each escalation consumes one unit of the per-job **escalation budget**
   (`ORCHESTRATOR_TIER_BUDGET`). When it's exhausted, or Tier 3 itself is
   blocked, the page fails with a recorded reason — no infinite retries —
   and the job reports `failure_reason` in its record and email.
4. The tier that actually produced a parsed page is cached per domain in
   `.state/tier_cache.json`, so the next run against that domain starts
   directly on the tier that worked last time.
5. If proxies are configured (`ORCHESTRATOR_PROXIES`), a `ProxyRotator`
   is attached to the Tier 2/3 sessions; Tier 1 stays direct.
6. `robots_txt_obey: true` (config default) makes the Spider engine skip
   disallowed paths; the count is reported as `robots_skipped`, never
   forced through.

### Overriding tiers manually

- **Per job:** `--tier http|stealth|browser` on the CLI, or `"fetch_tier"`
  in the POST body. This pins the *starting* tier; escalation above it
  still applies (pinning `browser` simply starts at the ceiling).
- **Per site:** set `requires_js: true` in the site's YAML when the site is
  confirmed to need JS-driven interaction (click pagination, infinite
  scroll) — the job then starts at Tier 3 without burning Tier 1/2 attempts.
- **Reset learned behavior:** delete the domain's entry from
  `.state/tier_cache.json` to force the next run back to Tier 1.

## Selector configs

One YAML per site in `orchestrator/configs/` (see `configs/example.yaml`).
All selection runs with Scrapling's adaptive engine enabled: elements are
saved on successful lookups (`auto_save`), and when a selector stops
matching, the orchestrator retries with `adaptive=True` to relocate the
saved element — a successful relocation is reported as a *healed* selector
in the job stats and email.

Field `type` tags drive validation: `text`, `price`, `url`, `date`, `int`,
`number`, `regex` (with `pattern`). Validation failures never drop a row —
the row is stored with `needs_review = true` and an explicit
`review_reason`. Rows fetched via Tier 2/3 are flagged `needs_review` by
default (lower confidence: stealth/browser pages are prone to partial loads
and challenge-page false positives).

## Review workflow

Rows land in `scraped_items_pending` (staging). Duplicates are prevented by
a unique hash of `(domain, url)`, so re-runs skip already-stored rows.

```bash
python -m orchestrator approve --job <job_id>        # everything from a job
python -m orchestrator approve --ids <uuid> <uuid>   # specific rows
python -m orchestrator reject  --job <job_id>        # delete from staging
```

Approval calls the `approve_pending_items` SQL function, which moves rows
into the final `scraped_items` table atomically. The same operations exist
on the API: `GET /items/pending`, `POST /items/approve`, `POST /items/reject`.

## Error handling contract

No exception crashes a job silently: config errors, fetch failures, broken
selectors, storage and email failures are each caught at their own layer,
recorded in the job's stats (`fields_failed`, `failure_reason`, job
`error`), persisted to `.state/jobs/<job_id>.json`, and surfaced in the
completion email. If Supabase is unreachable, scraped items are dumped to
`.state/unstored/<job_id>.json` instead of being lost.
