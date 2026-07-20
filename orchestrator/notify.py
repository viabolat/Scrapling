"""Component 5b — job-completion notifications via Resend.

If RESEND_API_KEY / NOTIFY_EMAIL_TO are not configured, the summary is
printed to the log instead of silently disappearing.
"""

from __future__ import annotations

import logging

from .models import JobParams, JobStats
from .settings import Settings

logger = logging.getLogger("orchestrator.notify")


def _summary_lines(params: JobParams, stats: JobStats, status: str) -> list[str]:
    lines = [
        f"Job {params.job_id} — {status.upper()}",
        f"Domain: {params.domain} (config: {params.config_name})",
        f"Pages: {stats.pages_succeeded}/{stats.pages_attempted} succeeded",
        f"Items extracted: {stats.items_extracted}",
        f"Items stored: {stats.items_stored} (duplicates skipped: {stats.items_duplicate})",
        f"Items flagged needs_review: {stats.items_needs_review}",
        f"Fetch tiers used: {', '.join(stats.tiers_used) or 'none'}",
    ]
    if stats.escalated:
        lines.append(f"⚠ ESCALATION HAPPENED — {len(stats.escalations)} escalation(s):")
        for esc in stats.escalations[:10]:
            lines.append(f"    {esc['from']} -> {esc['to']} on {esc['url']} ({esc['reason']})")
    if stats.escalation_budget_exhausted:
        lines.append("⚠ Tier 2/3 escalation budget was exhausted.")
    if stats.blocks_encountered:
        lines.append(f"Blocks encountered: {stats.blocks_encountered}")
    if stats.robots_skipped:
        lines.append(f"Paths skipped per robots.txt: {stats.robots_skipped}")
    if stats.fields_healed:
        healed = sorted({f["field"] for f in stats.fields_healed})
        lines.append(f"Selectors healed via adaptive matching: {', '.join(healed)}")
    if stats.fields_failed:
        failed = sorted({f["field"] for f in stats.fields_failed})
        lines.append(f"Fields that failed entirely: {', '.join(failed)}")
    if stats.failure_reason:
        lines.append(f"Failure reason: {stats.failure_reason}")
    return lines


def send_job_summary(params: JobParams, stats: JobStats, status: str, settings: Settings) -> bool:
    """Email the job summary. Returns True if an email was actually sent.

    Never raises — notification failure must not fail the job.
    """
    lines = _summary_lines(params, stats, status)
    text = "\n".join(lines)

    if not settings.resend_api_key or not settings.notify_email_to:
        logger.warning("Resend not configured (RESEND_API_KEY/NOTIFY_EMAIL_TO); summary:\n%s", text)
        return False

    try:
        import resend

        resend.api_key = settings.resend_api_key
        html = "<br>\n".join(line.replace(" ", "&nbsp;") if line.startswith("    ") else line for line in lines)
        resend.Emails.send(
            {
                "from": settings.notify_email_from,
                "to": [settings.notify_email_to],
                "subject": f"[scraper] {params.domain} job {params.job_id}: {status}"
                + (" (escalated)" if stats.escalated else ""),
                "html": f"<pre style='font-family:monospace'>{html}</pre>",
                "text": text,
            }
        )
        return True
    except Exception as exc:
        logger.error("Failed to send Resend notification: %s; summary:\n%s", exc, text)
        return False
