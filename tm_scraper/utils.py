"""
tm_scraper/utils.py
──────────────────────────────────────────────────────────────────────────────
Thin re-export of workers/utils.py.

This file used to be a verbatim copy of workers/utils.py, which meant every bug
fix had to be made twice.  The single implementation now lives in
workers/utils.py; the names below keep existing `from tm_scraper.utils import
safe_write` imports working unchanged.
"""

from workers.utils import (  # noqa: F401
    fetch,
    get_api_token,
    normalize_nulls,
    safe_write,
    strip_fields,
    strip_fields_list,
)

__all__ = [
    "fetch",
    "get_api_token",
    "normalize_nulls",
    "safe_write",
    "strip_fields",
    "strip_fields_list",
]
