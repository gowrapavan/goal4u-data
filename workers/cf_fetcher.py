#!/usr/bin/env python3
"""
workers/cf_fetcher.py
──────────────────────────────────────────────────────────────────────────────
Pro-level Cloudflare bypass fetcher — Playwright + Webshare Premium Proxies.

Strategy (tried in order):
  1. Playwright + playwright-stealth  →  executes the real CF JS challenge
     in a headless Chromium browser. This is the ONLY method that reliably
     works from GitHub Actions datacenter IPs because it runs actual JS.
  2. curl_cffi Chrome impersonation   →  fast, works locally / non-CF sites.
  3. Webshare Rotating Proxy          →  last resort if both above fail.

GitHub Actions requirements (add to your workflow YAML):
  - name: Install system deps for Playwright
    run: |
      pip install playwright playwright-stealth
      playwright install chromium --with-deps

Usage:
  from workers.cf_fetcher import fetch_html
  html = fetch_html("https://yallashoot.soccer/competition/...")
"""

from __future__ import annotations

import logging
import os
import random
import sys
import threading
import time
from typing import Optional

logger = logging.getLogger("cf_fetcher")

_warned: set[str] = set()


def _warn_once(key: str, message: str) -> None:
    """Log a warning the first time only (these fire on every request otherwise)."""
    if key not in _warned:
        _warned.add(key)
        logger.warning(message)


# Why the last fetch_html() call on THIS thread failed, e.g. "direct: HTTP 403; proxy: ProxyError".
_tl = threading.local()
_PERMANENT_STATUSES = {404, 410}      # the page does not exist — retrying / proxies / browsers cannot help
_PLAYWRIGHT_BROKEN = False            # set when Playwright is installed but its browser is not


def _reset_reason() -> None:
    _tl.reasons = []


def _note(tag: str, text: str) -> None:
    reasons = getattr(_tl, "reasons", None)
    if reasons is None:
        reasons = _tl.reasons = []
    item = f"{tag}: {text}"
    if item not in reasons:
        reasons.append(item)


def last_failure_reason() -> str:
    """Why the most recent fetch_html() call on this thread returned None ('' if it did not fail)."""
    return "; ".join(getattr(_tl, "reasons", []) or [])


def _permanently_missing() -> bool:
    return any(f"HTTP {s}" in r for r in getattr(_tl, "reasons", []) for s in _PERMANENT_STATUSES)

# ── Config ────────────────────────────────────────────────────────────────────

_TIMEOUT_MS  = 30_000          # Playwright page timeout  (ms)
_WAIT_MS     = 4_000           # Extra wait after page load for CF to resolve (ms)
_HTTP_TIMEOUT = 20             # curl_cffi / urllib timeout (seconds)
_MAX_RETRIES  = 3              # retries per method

# Randomise Chrome version so each run looks like a slightly different browser
_CHROME_VERSIONS = [
    "chrome120", "chrome119", "chrome118",
    "chrome116", "chrome110", "chrome107",
]


# ── Method 1: Playwright stealth ──────────────────────────────────────────────

def _fetch_with_playwright(url: str) -> Optional[str]:
    """
    Launch a real Chromium browser, solve the CF JS challenge, return HTML.
    Requires:  pip install playwright playwright-stealth
               playwright install chromium --with-deps
    """
    try:
        from playwright.sync_api import sync_playwright
        try:
            from playwright_stealth import stealth_sync
            _has_stealth = True
        except ImportError:
            _has_stealth = False
            logger.debug("playwright-stealth not installed — running without stealth patch")

        with sync_playwright() as p:
            # NOTE: headless=False used to be tried on CI on the assumption
            # that Xvfb was providing a virtual display there. It isn't (no
            # workflow step starts Xvfb), so headed launches on GitHub
            # Actions always crashed with "Missing X server or $DISPLAY"
            # before even reaching the page. Since this method is already
            # last-resort (see fetch_html()'s ordering) and has a 0%
            # documented success rate on CI anyway, always run headless.
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--window-size=1920,1080",
                ],
            )

            ctx = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1920, "height": 1080},
                locale="en-US",
                timezone_id="America/New_York",
                # Realistic headers
                extra_http_headers={
                    "Accept-Language": "en-US,en;q=0.9",
                    "Accept-Encoding": "gzip, deflate, br",
                    "Accept": (
                        "text/html,application/xhtml+xml,application/xml;"
                        "q=0.9,image/avif,image/webp,*/*;q=0.8"
                    ),
                    "Upgrade-Insecure-Requests": "1",
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "none",
                    "Sec-Fetch-User": "?1",
                },
            )

            page = ctx.new_page()

            if _has_stealth:
                stealth_sync(page)          # patches navigator.webdriver etc.

            # Navigate and wait for CF to finish its challenge
            resp = page.goto(url, wait_until="domcontentloaded", timeout=_TIMEOUT_MS)

            if resp and resp.status == 403:
                logger.warning("[Playwright] Got 403 — waiting for CF challenge resolution...")
                # CF challenge pages redirect automatically; wait for network idle
                try:
                    page.wait_for_load_state("networkidle", timeout=15_000)
                except Exception:
                    pass

            # Extra settle time for JS-rendered content
            page.wait_for_timeout(_WAIT_MS)

            # Verify we're past the challenge (CF challenge page title = "Just a moment...")
            title = page.title()
            if "just a moment" in title.lower():
                logger.warning("[Playwright] CF challenge NOT resolved (title: %r)", title)
                browser.close()
                return None

            html = page.content()
            browser.close()

            logger.info("[Playwright] ✓ Fetched %d chars from %s", len(html), url)
            return html

    except ImportError:
        _warn_once(
            "playwright",
            "[Playwright] is not installed — the browser fallback is unavailable "
            "(pip install playwright playwright-stealth && playwright install chromium)",
        )
        return None
    except Exception as exc:
        global _PLAYWRIGHT_BROKEN
        msg = str(exc)
        if "Executable doesn't exist" in msg or "playwright install" in msg:
            _PLAYWRIGHT_BROKEN = True
            _warn_once(
                "playwright-browser",
                "[Playwright] is installed but its browser is not — browser fallback disabled for this run. "
                "To enable it:  playwright install chromium   (or set SKIP_PLAYWRIGHT=true to silence this)",
            )
            _note("playwright", "browser not installed")
        else:
            first_line = (msg.splitlines() or [""])[0][:200]
            logger.warning("[Playwright] Failed: %s", first_line)
            _note("playwright", first_line)
        return None


# ── Method 2: curl_cffi TLS impersonation ────────────────────────────────────

# Browser profiles this curl_cffi build rejected ("Impersonating chrome118 is not supported").
# Newer curl_cffi releases drop old Chrome versions, so we learn which ones are unusable at
# runtime instead of hard-coding it, and fall back to the generic "chrome" alias (= newest supported).
_BAD_IMPERSONATE: set[str] = set()


def _pick_impersonation() -> str:
    usable = [v for v in _CHROME_VERSIONS if v not in _BAD_IMPERSONATE]
    return random.choice(usable) if usable else "chrome"


def _is_impersonate_error(exc: Exception) -> bool:
    return type(exc).__name__ == "ImpersonateError" or "Impersonating" in str(exc)


def _fetch_with_curl_cffi(url: str, proxy: Optional[str] = None) -> Optional[str]:
    """
    Fast TLS-fingerprint spoof via curl_cffi.
    Works against sites using TLS-based bot detection (not CF JS challenge).
    Still useful as a fast path locally or on non-CF-challenged pages.
    """
    try:
        from curl_cffi import requests as cffi_requests
    except ImportError:
        _warn_once(
            "curl_cffi",
            "[curl_cffi] is NOT installed for this Python (%s) — pages cannot be fetched. "
            "Fix:  \"%s\" -m pip install -r requirements.txt" % (sys.executable, sys.executable),
        )
        return None

    tag = "proxy" if proxy else "direct"
    proxies = {"http": proxy, "https": proxy} if proxy else None
    impersonate = _pick_impersonation()
    session = cffi_requests.Session(impersonate=impersonate)

    attempt = 0
    while attempt < _MAX_RETRIES:
        attempt += 1
        try:
            resp = session.get(
                url,
                timeout=_HTTP_TIMEOUT,
                proxies=proxies,
                headers={
                    "Accept-Language": "en-US,en;q=0.9",
                    "Referer": "https://www.google.com/",
                    "DNT": "1",
                },
            )

            if resp.status_code == 200:
                # Reject CF challenge HTML
                if "just a moment" in resp.text[:500].lower():
                    logger.debug("[curl_cffi] Got CF challenge page — not useful")
                    _note(tag, "Cloudflare challenge page")
                    return None
                logger.info("[curl_cffi] ✓ %s (attempt %d)", url, attempt)
                return resp.text

            logger.debug("[curl_cffi] HTTP %d on attempt %d", resp.status_code, attempt)
            _note(tag, f"HTTP {resp.status_code}")
            if resp.status_code in _PERMANENT_STATUSES:
                return None                       # page does not exist: retrying is pointless
            if attempt < _MAX_RETRIES:
                time.sleep(5 * attempt)

        except Exception as e:                    # noqa: BLE001
            if _is_impersonate_error(e) and impersonate != "chrome":
                # Not a network problem: this browser profile is unsupported by the installed
                # curl_cffi. Remember that, switch profile and retry without using up an attempt.
                _BAD_IMPERSONATE.add(impersonate)
                logger.debug("[curl_cffi] %s unsupported by this curl_cffi — switching", impersonate)
                impersonate = _pick_impersonation()
                session = cffi_requests.Session(impersonate=impersonate)
                attempt -= 1
                continue
            logger.debug("[curl_cffi] Error attempt %d: %s", attempt, e)
            _note(tag, f"{type(e).__name__}: {str(e)[:80]}")
            if attempt < _MAX_RETRIES:
                time.sleep(5 * attempt)

    return None


# ── Method 3: Webshare Rotating Endpoint ─────────────────────────────────────

def _fetch_with_webshare_proxy(url: str) -> Optional[str]:
    """
    Try curl_cffi through the Webshare Rotating Proxy Endpoint.
    Webshare handles the IP rotation automatically per request.
    """
    proxy_url = os.environ.get("WEBSHARE_PROXY_URL")

    if not proxy_url:
        _warn_once("webshare", "[Webshare] WEBSHARE_PROXY_URL is not set — proxy fallback disabled "
                               "(optional; only needed if direct requests get blocked)")
        return None

    logger.info("[Webshare] Trying request via rotating proxy endpoint...")

    # We retry a few times because the IP changes automatically on every request
    for attempt in range(1, 4):
        result = _fetch_with_curl_cffi(url, proxy=proxy_url)
        if result:
            logger.info("[Webshare] ✓ Success via rotating proxy (Attempt %d)", attempt)
            return result
            
        logger.debug("[Webshare] Rotating proxy attempt %d failed, retrying...", attempt)
        time.sleep(2)

    logger.warning("[Webshare] All proxy attempts failed for %s", url)
    return None


# ── Public API ────────────────────────────────────────────────────────────────

def fetch_html(url: str, retries: int = 2) -> Optional[str]:
    """
    Fetch HTML from a Cloudflare-protected page using a cascade of methods.

    Order (revised — see NOTE below):
      1. curl_cffi             (fast, ~1-3s, works locally and is usually
                                 what actually succeeds via the proxy too)
      2. curl_cffi + Webshare  (the one that reliably bypasses CF in CI)
      3. Playwright + stealth  (slow, ~20-90s; skipped on CI by default)

    NOTE on ordering: Playwright used to be tried FIRST on every CI run.
    In production it has never once solved this site's Cloudflare JS
    challenge from GitHub Actions' datacenter IPs (100% failure rate
    across every run we've logged) — it just burns 2 attempts x ~20-45s
    each (~35-90s) per match before falling through to Webshare, which is
    the method that actually works. For a 78-match run that's 30-60+
    wasted minutes for nothing. Webshare is now tried first/second, and
    Playwright is kept only as a last-resort fallback in case the site's
    CF rules change later — set SKIP_PLAYWRIGHT=false to re-enable it on
    CI if you ever see it start succeeding again.

    Args:
        url:     The URL to fetch.
        retries: How many times to retry the Playwright method before
                 giving up (only used if Playwright isn't skipped).

    Returns:
        HTML string on success, None if all methods fail.
    """
    is_ci = os.environ.get("CI", "").lower() in ("true", "1", "yes")
    _reset_reason()

    # ── 1. Fast path: curl_cffi direct (no proxy) ──
    logger.info("[fetch_html] curl_cffi attempt for %s", url)
    html = _fetch_with_curl_cffi(url)
    if html:
        return html
    if _permanently_missing():       # HTTP 404/410 — no proxy or browser will make it appear
        return None

    # ── 2. curl_cffi through Webshare rotating proxy ──
    # This is empirically the method that bypasses this site's CF rules
    # from datacenter IPs — try it before paying Playwright's time cost.
    logger.info("[fetch_html] Trying Webshare proxy for %s", url)
    html = _fetch_with_webshare_proxy(url)
    if html:
        return html

    # ── 3. Last resort: Playwright + stealth ──
    # Default-skipped on CI since it has a 0% success rate against this
    # site in practice. Override with SKIP_PLAYWRIGHT=false to re-enable.
    default_skip = "true" if is_ci else "false"
    skip_playwright = os.environ.get("SKIP_PLAYWRIGHT", default_skip).lower() in ("1", "true", "yes")

    if _PLAYWRIGHT_BROKEN:
        return None
    if skip_playwright:
        logger.warning(
            "[fetch_html] curl_cffi + Webshare both failed for %s — "
            "Playwright skipped (SKIP_PLAYWRIGHT=%s)", url, skip_playwright,
        )
        return None

    for attempt in range(1, retries + 1):
        logger.info("[fetch_html] Playwright attempt %d/%d for %s", attempt, retries, url)
        html = _fetch_with_playwright(url)
        if html:
            return html
        if _PLAYWRIGHT_BROKEN:
            break
        if attempt < retries:
            sleep_s = 10 * attempt
            logger.info("[fetch_html] Playwright failed — sleeping %ds before retry", sleep_s)
            time.sleep(sleep_s)

    return None