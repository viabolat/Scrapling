"""Orchestration layer around the Scrapling fork.

Fully isolated from the `scrapling/` package — it only imports Scrapling's
public API, so the fork stays cleanly mergeable with upstream.
"""

__version__ = "0.1.0"
