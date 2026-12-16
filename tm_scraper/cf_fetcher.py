"""
tm_scraper/cf_fetcher.py
──────────────────────────────────────────────────────────────────────────────
Thin re-export of workers/cf_fetcher.py.

This file used to be a near-copy of workers/cf_fetcher.py (the two had already
drifted apart on the Playwright headless handling).  The single implementation
now lives in workers/cf_fetcher.py; `from tm_scraper.cf_fetcher import
fetch_html` keeps working unchanged.
"""

from workers.cf_fetcher import fetch_html, last_failure_reason  # noqa: F401

__all__ = ["fetch_html", "last_failure_reason"]
