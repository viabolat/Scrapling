"""Component 1 — job trigger: CLI and (optional) FastAPI endpoint.

CLI:
    python -m orchestrator run --domain sample.com --pages 3 --config sample_config
    python -m orchestrator status <job_id>
    python -m orchestrator jobs
    python -m orchestrator approve --job <job_id>          # or --ids id1 id2
    python -m orchestrator reject  --job <job_id>
    python -m orchestrator serve --port 8000               # FastAPI on Render

API (requires fastapi+uvicorn, see requirements.txt):
    POST /jobs {domain, pages, config, fetch_tier?} -> {"job_id": ...} immediately;
    the scrape runs as a FastAPI BackgroundTask (threadpool — no Celery/Redis).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

from .models import JobParams, TIER_AUTO, TIER_ORDER
from .runner import JobStore, run_job
from .settings import Settings

TIER_CHOICES = [TIER_AUTO, *TIER_ORDER]


def _configure_logging() -> None:
    """Give orchestrator.* loggers (runner, notify) a formatted handler —
    without this, job failures and notification errors only reach stderr
    via Python's unformatted last-resort handler."""
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


# ---------------------------------------------------------------- FastAPI app

def create_app():
    try:
        from fastapi import BackgroundTasks, FastAPI, HTTPException
        from pydantic import BaseModel, Field
    except ImportError as exc:
        raise SystemExit(
            "FastAPI mode needs extra deps: pip install -r orchestrator/requirements.txt"
        ) from exc

    _configure_logging()
    settings = Settings.load()
    app = FastAPI(title="Scrapling Orchestrator")

    class JobRequest(BaseModel):
        domain: str
        pages: int = Field(gt=0, le=500)
        config: str
        fetch_tier: str = TIER_AUTO

    class ReviewRequest(BaseModel):
        item_ids: list[str] | None = None
        job_id: str | None = None

    @app.post("/jobs", status_code=202)
    def submit_job(req: JobRequest, background: BackgroundTasks):
        if req.fetch_tier not in TIER_CHOICES:
            raise HTTPException(422, f"fetch_tier must be one of {TIER_CHOICES}")
        params = JobParams(
            domain=req.domain, pages=req.pages, config_name=req.config, fetch_tier=req.fetch_tier
        )
        # run_job is sync on purpose: BackgroundTasks executes it in the
        # threadpool, so this endpoint returns the job_id immediately.
        background.add_task(run_job, params, settings)
        return {"job_id": params.job_id, "status": "queued"}

    @app.get("/jobs")
    def list_jobs():
        return JobStore(settings).list()

    @app.get("/jobs/{job_id}")
    def job_status(job_id: str):
        record = JobStore(settings).get(job_id)
        if record is None:
            raise HTTPException(404, f"unknown job_id {job_id!r}")
        return record

    @app.get("/items/pending")
    def pending_items(job_id: str | None = None, limit: int = 100):
        from . import storage

        return storage.list_pending(settings, job_id=job_id, limit=limit)

    @app.post("/items/approve")
    def approve(req: ReviewRequest):
        from . import storage

        moved = storage.approve_items(settings, item_ids=req.item_ids, job_id=req.job_id)
        return {"approved": moved}

    @app.post("/items/reject")
    def reject(req: ReviewRequest):
        from . import storage

        removed = storage.reject_items(settings, item_ids=req.item_ids, job_id=req.job_id)
        return {"rejected": removed}

    return app


# ---------------------------------------------------------------------- CLI

def _cmd_run(args, settings: Settings) -> int:
    params = JobParams(
        domain=args.domain, pages=args.pages, config_name=args.config, fetch_tier=args.tier
    )
    # job_id first, before any blocking work, so callers can track it even
    # while the scrape runs in this process's foreground.
    print(f"job_id: {params.job_id}")
    record = run_job(params, settings)
    print(json.dumps(record.to_dict(), indent=2, default=str))
    return 0 if record.status.startswith("completed") else 1


def _cmd_status(args, settings: Settings) -> int:
    record = JobStore(settings).get(args.job_id)
    if record is None:
        print(f"unknown job_id {args.job_id!r}", file=sys.stderr)
        return 1
    print(json.dumps(record, indent=2))
    return 0


def _cmd_jobs(_args, settings: Settings) -> int:
    for job in JobStore(settings).list():
        print(f"{job['job_id']}  {job['status']:<22}  {job['created_at']}  "
              f"{job['params']['domain']} ({job['params']['config_name']})")
    return 0


def _cmd_review(args, settings: Settings, action: str) -> int:
    from . import storage

    fn = storage.approve_items if action == "approve" else storage.reject_items
    try:
        count = fn(settings, item_ids=args.ids or None, job_id=args.job)
    except storage.StorageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{action}d {count} item(s)")
    return 0


def _cmd_serve(args, _settings: Settings) -> int:
    try:
        import uvicorn
    except ImportError:
        print("serve mode needs uvicorn: pip install -r orchestrator/requirements.txt", file=sys.stderr)
        return 1
    uvicorn.run(create_app(), host=args.host, port=args.port)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m orchestrator", description="Scrapling scrape orchestrator")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Trigger a scoped scrape job")
    p_run.add_argument("--domain", required=True)
    p_run.add_argument("--pages", type=int, required=True)
    p_run.add_argument("--config", required=True, help="Selector config name (YAML in orchestrator/configs) or path")
    p_run.add_argument("--tier", choices=TIER_CHOICES, default=TIER_AUTO, help="Fetch tier override (default: auto)")

    p_status = sub.add_parser("status", help="Show a job record")
    p_status.add_argument("job_id")

    sub.add_parser("jobs", help="List recent jobs")

    for action in ("approve", "reject"):
        p = sub.add_parser(action, help=f"{action.capitalize()} pending items")
        p.add_argument("--job", help="Apply to all pending items of this job_id")
        p.add_argument("--ids", nargs="*", help="Specific pending item ids")

    p_serve = sub.add_parser("serve", help="Run the FastAPI server")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=8000)

    args = parser.parse_args(argv)
    _configure_logging()
    settings = Settings.load()

    if args.command == "run":
        return _cmd_run(args, settings)
    if args.command == "status":
        return _cmd_status(args, settings)
    if args.command == "jobs":
        return _cmd_jobs(args, settings)
    if args.command in ("approve", "reject"):
        return _cmd_review(args, settings, args.command)
    if args.command == "serve":
        return _cmd_serve(args, settings)
    parser.error(f"unknown command {args.command!r}")
    return 2
