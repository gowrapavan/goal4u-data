"""
workers/fetch_videos.py
──────────────────────────────────────────────────────────────────────────────
Collects recent football highlight VIDEOS and YouTube SHORTS from a list of
channels and saves them as JSON for the frontend.

Output — a SHARDED DATASET, so no single JSON file ever grows without bound
(every file uses the same {_meta, data} envelope as the other workers):

    data/videos/index.json            manifest: totals + the list of shards per kind
    data/videos/latest.json           newest LATEST_COUNT videos and shorts (fast first load)
    data/videos/videos/YYYY-MM.json   highlight videos (1–10 min), one file per upload month
    data/videos/shorts/YYYY-MM.json   YouTube Shorts, one file per upload month

A shard is only rewritten while its month is current; older months never change again.

Run:
    python -m workers.fetch_videos                    # videos + shorts
    python -m workers.fetch_videos --only shorts
    python -m workers.fetch_videos --import old/videos.json   # load an old single-file JSON into the dataset
    python -m workers.fetch_videos --channel UC14UlmYlSNiQCBe9Eookf_A --dry-run
    python main.py --only videos                      # same thing via the pipeline

API keys (never hard-code them — put them in .env locally, or in the GitHub
repository secret YOUTUBE_API_KEYS):
    YOUTUBE_API_KEYS=key1,key2,key3      # comma / newline separated; rotated on quota errors
    YOUTUBE_API_KEY=key                  # single-key alternative

Quota
─────
The old approach (search.list) costs 100 units per channel.  This worker reads each
channel's *playlists* instead (1 unit per call), which is ~25x cheaper:

    UULF<id>  long-form uploads (no Shorts, no live)
    UUSH<id>  Shorts only
    UU<id>    all uploads            (fallback if one of the above does not exist)

UULF / UUSH are an unofficial-but-long-standing YouTube convention, so every channel
falls back to the plain uploads playlist plus a duration rule if they ever disappear.
Typical cost: ~4 units per channel per run + 1 unit per brand-new video (comments).
The default quota is 10,000 units/day per key.

This script stores metadata and embed links only — it does not download video files.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import requests

from workers.utils import safe_write  # also loads a local .env if python-dotenv is installed

logger = logging.getLogger(__name__)

# ── CONFIG ────────────────────────────────────────────────────────────────────

API_BASE   = "https://www.googleapis.com/youtube/v3"
SOURCE_TAG = "YouTube Data API v3"

OUTPUT_DIR   = Path("data/videos")
SHARD_DIRS   = {"videos": OUTPUT_DIR / "videos", "shorts": OUTPUT_DIR / "shorts"}
INDEX_FILE   = OUTPUT_DIR / "index.json"
LATEST_FILE  = OUTPUT_DIR / "latest.json"

CHANNEL_IDS = [
    # Top clubs
    "UC14UlmYlSNiQCBe9Eookf_A",  # FC Barcelona
    "UCWV3obpZVGgJ3j9FVhEjF2Q",  # Real Madrid
    "UCkzCjdRMrW2vXLx8mvPVLdQ",  # Manchester City
    "UC9LQwHZoucFT94I2h6JOcjw",  # Liverpool FC
    "UCt9a_qP9CqHCNwilf-iULag",  # PSG
    "UCLzKhsxrExAC6yAdtZ-BOWw",  # Juventus
    "UCKcx1uK38H4AOkmfv4ywlrg",  # AC Milan
    "UCvXzEblUa0cfny4HAJ_ZOWw",  # Inter Milan
    "UCSZ21xyG8w_33KriMM69IxQ",
    "UCooTLkxcpnTNx6vfOovfBFA",
    "UCd09ztChTkJ9dlY6RLawSog",
    "UC2bW_AY9BlbYLGJSXAbjS4Q",
    "UCWsDFcIhY2DBi3GB5uykGXA",
    "UCQBxzdEPXjy05MtpfbdtMxQ",
    "UCSZbXT5TLLW_i-5W8FZpFsg",
    "UCE97AW7eR8VVbVPBy4cCLKg",
    "UCKvn9VBLAiLiYL4FFJHri6g",
    "UCI4hFxNmsvfkus2-XC9MOng",
    # Popular leagues & competitions
    # "UCTv-XvfzLX3i4IGWAm4sbmA",  # LaLiga — embedding not allowed
    "UCG5qGWdu8nIRZqJ_GgDwQ-w",  # Premier League
    "UCU2PacFf99vhb3hNiYDmxww",  # Champions League (UEFA)
    # Other clubs & channels
    "UCuzKFwdh7z2GHcIOX_tXgxA",  # Atlético Madrid
    "UC3Ad7MMhJ1NHAkYbtgbVJ1Q",  # Hamid TV (shorts / highlights content)
    "UCyGa1YEx9ST66rYrJTGIKOw",  # UEFA (allows embedding; avoid FIFA content)
    # Additional safe channels
    "UCcclZ7Nbh0U383eP0N-nV0g",  # 433
    "UCBTy8j2cPy6zw68godcE7MQ",  # AFTV
    "UCK8rTVgp3-MebXkmeJcQb1Q",  # Borussia Dortmund
    "UCnpdLn1-k-DcyWi0bNezRig",
    "UCUGj4_2zT8gY_O_xaiCsR6A",
    "UCL6KKxaCCnOJFaxV53Clp1A",
    "UC_apha4piyJCHSuYZbSi8uA",
    "UCeBYAZ84AQA2WVHGjpKRy7A",
]
CHANNEL_IDS = list(dict.fromkeys(CHANNEL_IDS))   # de-duplicate, keep order

DAYS_BACK = 60                      # ignore anything older than this

# videos
VIDEOS_PER_CHANNEL   = 1            # newest N valid videos per channel, per run
VIDEO_MIN_SECONDS    = 60
VIDEO_MAX_SECONDS    = 10 * 60
VIDEO_TITLE_KEYWORDS = ["highlight"]   # case-insensitive, matched in title + description; [] = no filter

# shorts
SHORTS_PER_CHANNEL   = 2
SHORT_MAX_SECONDS    = 180          # Shorts can be up to 3 min since Oct 2024
SHORT_TITLE_KEYWORDS: list[str] = []

# how many of each channel's most recent uploads to inspect
SCAN_LIMIT = {"videos": 25, "shorts": 10}

REQUIRE_EMBEDDABLE   = True         # skip videos the owner blocked from embedding
MIN_COMMENTS         = 3            # fewer than this -> store no comments
MAX_COMMENTS         = 10
COMMENTS_FOR_SHORTS  = False
LATEST_COUNT         = 60           # items per kind in latest.json
MAX_SHARD_ITEMS      = 3000         # safety valve per month-file (~9 MB with comments; never reached in practice)

PLAYLIST_PREFIX = {"videos": "UULF", "shorts": "UUSH"}
QUOTA_REASONS   = {"quotaExceeded", "dailyLimitExceeded"}
BAD_KEY_REASONS = {"keyInvalid", "keyExpired", "accessNotConfigured", "ipRefererBlocked"}


# ── ERRORS ────────────────────────────────────────────────────────────────────

class QuotaExhausted(Exception):
    """Every configured API key has hit its daily quota (or is invalid)."""


class ApiError(Exception):
    def __init__(self, status: int, reason: str, message: str = ""):
        super().__init__(f"HTTP {status} {reason} {message}".strip())
        self.status = status
        self.reason = reason


# ── API CLIENT (key rotation) ─────────────────────────────────────────────────

def load_keys() -> list[str]:
    """Read keys from YOUTUBE_API_KEYS (comma/newline separated) and/or YOUTUBE_API_KEY."""
    raw = os.environ.get("YOUTUBE_API_KEYS", "") + "," + os.environ.get("YOUTUBE_API_KEY", "")
    keys = [k.strip() for k in re.split(r"[,\s]+", raw) if k.strip()]
    return list(dict.fromkeys(keys))


def _mask(key: str) -> str:
    return key[:6] + "…" if len(key) > 6 else "…"


class YouTubeClient:
    """Thin requests wrapper that rotates to the next key when one runs out of quota."""

    def __init__(self, keys: list[str]):
        self.keys = list(keys)
        self.dead: set[str] = set()
        self.calls = 0

    def _current(self) -> str:
        for k in self.keys:
            if k not in self.dead:
                return k
        raise QuotaExhausted("all API keys exhausted")

    def get(self, endpoint: str, **params: Any) -> dict:
        """
        GET /youtube/v3/<endpoint>.  Returns the parsed JSON.
        Raises QuotaExhausted when no usable key is left, ApiError for any other failure.
        """
        url = f"{API_BASE}/{endpoint}"
        transient = 0
        for _ in range(len(self.keys) + 4):
            key = self._current()
            try:
                resp = requests.get(url, params={**params, "key": key}, timeout=20)
            except requests.RequestException as exc:
                transient += 1
                logger.warning("%s: network error (%s) — retry %d", endpoint, exc, transient)
                if transient > 2:
                    raise ApiError(0, "network", str(exc))
                time.sleep(2 * transient)
                continue
            self.calls += 1

            if resp.status_code == 200:
                return resp.json()

            reason, message = _error_details(resp)

            if resp.status_code == 403 and reason in QUOTA_REASONS:
                logger.warning("Quota exhausted for key %s — rotating", _mask(key))
                self.dead.add(key)
                continue
            if reason in BAD_KEY_REASONS or "api key not valid" in message.lower():
                logger.warning("Key %s rejected (%s) — skipping it", _mask(key), reason or "invalid")
                self.dead.add(key)
                continue
            if reason == "rateLimitExceeded" or resp.status_code in (500, 502, 503, 504):
                transient += 1
                if transient > 2:
                    raise ApiError(resp.status_code, reason or "server", message)
                time.sleep(2 * transient)
                continue
            raise ApiError(resp.status_code, reason, message)
        raise QuotaExhausted("no usable API key")


def _error_details(resp: requests.Response) -> tuple[str, str]:
    try:
        err = resp.json().get("error", {})
        reason = (err.get("errors") or [{}])[0].get("reason", "")
        return reason, err.get("message", "")
    except ValueError:
        return "", resp.text[:200]


# ── HELPERS ───────────────────────────────────────────────────────────────────

_ISO_DURATION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def parse_duration_to_seconds(duration: str) -> int:
    m = _ISO_DURATION.match(duration or "")
    if not m:
        return 0
    d, h, mi, s = (int(g or 0) for g in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def _parse_ts(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def playlist_id(channel_id: str, kind: Optional[str]) -> str:
    """UC<rest> -> UULF<rest> (videos) / UUSH<rest> (shorts) / UU<rest> (all uploads)."""
    if not channel_id.startswith("UC"):
        raise ValueError(f"not a channel id: {channel_id}")
    return (PLAYLIST_PREFIX[kind] if kind else "UU") + channel_id[2:]


def _best_thumbnail(thumbs: dict) -> str:
    for size in ("maxres", "standard", "high", "medium", "default"):
        if thumbs.get(size, {}).get("url"):
            return thumbs[size]["url"]
    return ""


def _chunks(seq: list, n: int):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


# ── FETCH STEPS ───────────────────────────────────────────────────────────────

def list_playlist(client: YouTubeClient, pl_id: str, limit: int) -> list[dict]:
    data = client.get("playlistItems", part="snippet,contentDetails",
                      playlistId=pl_id, maxResults=min(limit, 50))
    out = []
    for it in data.get("items", []):
        cd, sn = it.get("contentDetails", {}), it.get("snippet", {})
        vid = cd.get("videoId") or sn.get("resourceId", {}).get("videoId")
        if vid:
            out.append({
                "videoId":     vid,
                "publishedAt": cd.get("videoPublishedAt") or sn.get("publishedAt"),
                "title":       sn.get("title", ""),
                "description": sn.get("description", ""),
            })
    return out


def candidates_for_channel(
    client: YouTubeClient, channel_id: str, kind: str, since: datetime,
) -> tuple[list[dict], bool]:
    """
    Recent uploads of one channel for one kind.
    Returns (items, used_fallback).  used_fallback=True means the kind-specific playlist
    was missing, so these come from the all-uploads playlist and are classified by duration.
    """
    used_fallback = False
    try:
        items = list_playlist(client, playlist_id(channel_id, kind), SCAN_LIMIT[kind])
    except ApiError as exc:
        if exc.reason != "playlistNotFound":
            raise
        # no Shorts / long-form playlist: the channel has none, or YouTube changed the scheme
        items = list_playlist(client, playlist_id(channel_id, None), 50)
        used_fallback = True

    keep = []
    keywords = [k.lower() for k in (VIDEO_TITLE_KEYWORDS if kind == "videos" else SHORT_TITLE_KEYWORDS)]
    for it in items:
        published = _parse_ts(it["publishedAt"])
        if published is None or published < since:
            continue
        if keywords:
            text = f"{it['title']} {it['description']}".lower()
            if not any(k in text for k in keywords):
                continue
        keep.append(it)
    return keep, used_fallback


def fetch_details(client: YouTubeClient, ids: list[str]) -> dict[str, dict]:
    """videos.list for many ids (1 quota unit per 50)."""
    out: dict[str, dict] = {}
    for batch in _chunks(ids, 50):
        try:
            data = client.get("videos", part="contentDetails,snippet,status,statistics", id=",".join(batch))
        except ApiError as exc:
            logger.warning("videos.list failed for %d ids: %s", len(batch), exc)
            continue
        for item in data.get("items", []):
            out[item["id"]] = item
    return out


def fetch_channel_info(client: YouTubeClient, channel_ids: list[str]) -> dict[str, dict]:
    """channels.list for many ids (1 quota unit per 50) -> {id: {"title","logo"}}."""
    out: dict[str, dict] = {}
    for batch in _chunks(channel_ids, 50):
        try:
            data = client.get("channels", part="snippet", id=",".join(batch))
        except ApiError as exc:
            logger.warning("channels.list failed: %s", exc)
            continue
        for item in data.get("items", []):
            sn = item.get("snippet", {})
            out[item["id"]] = {"title": sn.get("title", ""), "logo": _best_thumbnail(sn.get("thumbnails", {}))}
    return out


def fetch_comments(client: YouTubeClient, video_id: str) -> list[dict]:
    try:
        data = client.get("commentThreads", part="snippet", videoId=video_id,
                          maxResults=MAX_COMMENTS, order="relevance", textFormat="plainText")
    except ApiError:          # comments disabled, video private, etc.
        return []
    comments = []
    for item in data.get("items", []):
        sn = item["snippet"]["topLevelComment"]["snippet"]
        comments.append({
            "author":      sn.get("authorDisplayName"),
            "text":        sn.get("textDisplay"),
            "likeCount":   sn.get("likeCount", 0),
            "publishedAt": sn.get("publishedAt"),
        })
    return comments if len(comments) >= MIN_COMMENTS else []


def _is_valid(kind: str, item: dict, seconds: int, fallback: bool) -> bool:
    status = item.get("status", {})
    if status.get("privacyStatus", "public") != "public":
        return False
    if REQUIRE_EMBEDDABLE and not status.get("embeddable", True):
        return False
    if item.get("snippet", {}).get("liveBroadcastContent", "none") != "none":
        return False
    if kind == "videos":
        # in fallback mode Shorts are mixed in, so only trust clearly long videos
        lo = SHORT_MAX_SECONDS if fallback else VIDEO_MIN_SECONDS
        return lo <= seconds <= VIDEO_MAX_SECONDS
    # shorts: in fallback mode stick to the classic <=60s definition
    hi = 60 if fallback else SHORT_MAX_SECONDS
    return 0 < seconds <= hi


def _build_record(kind: str, item: dict, seconds: int) -> dict:
    sn, stats = item["snippet"], item.get("statistics", {})
    vid = item["id"]
    rec = {
        "videoId":     vid,
        "kind":        "short" if kind == "shorts" else "video",
        "title":       sn.get("title", ""),
        "uploadDate":  sn.get("publishedAt"),
        "channelId":   sn.get("channelId"),
        "channelName": sn.get("channelTitle", ""),
        "duration":    seconds,
        "thumbnail":   _best_thumbnail(sn.get("thumbnails", {})),
        "tags":        sn.get("tags", []),
        "viewCount":   int(stats["viewCount"]) if "viewCount" in stats else None,
        "likeCount":   int(stats["likeCount"]) if "likeCount" in stats else None,
        "watchUrl":    f"https://www.youtube.com/watch?v={vid}",
        "embedUrl":    f"https://www.youtube.com/embed/{vid}?enablejsapi=1&controls=1&modestbranding=1&autoplay=0",
        "comments":    [],
    }
    if kind == "shorts":
        rec["shortsUrl"] = f"https://www.youtube.com/shorts/{vid}"
    return rec


def collect(
    client: YouTubeClient,
    channel_ids: list[str],
    kinds: list[str],
    days_back: int,
    known: dict[str, dict[str, dict]],
) -> tuple[dict[str, list[dict]], bool]:
    """
    Gather new records for every kind.  Returns ({kind: [records]}, quota_exhausted).
    If quota runs out part-way, whatever was gathered so far is still returned.
    `known` = already-stored records per kind {kind: {videoId: record}} (used to skip comment calls).
    """
    since = datetime.now(timezone.utc) - timedelta(days=days_back)
    exhausted = False

    # phase 1: candidate uploads per channel / kind
    cands: dict[tuple[str, str], dict] = {}
    try:
        for channel_id in channel_ids:
            for kind in kinds:
                try:
                    items, fb = candidates_for_channel(client, channel_id, kind, since)
                except ApiError as exc:
                    logger.warning("%s [%s]: skipped (%s)", channel_id, kind, exc)
                    continue
                for it in items:
                    cands[(kind, it["videoId"])] = {**it, "channelId": channel_id, "fallback": fb}
    except QuotaExhausted:
        exhausted = True

    # phase 2: details for every candidate, batched across channels
    details: dict[str, dict] = {}
    if cands and not exhausted:
        try:
            details = fetch_details(client, sorted({vid for _, vid in cands}))
        except QuotaExhausted:
            exhausted = True

    # phase 3: validate, then keep the newest N per (channel, kind)
    per_group: dict[tuple[str, str], list[dict]] = {}
    for (kind, vid), cand in cands.items():
        item = details.get(vid)
        if not item:
            continue
        seconds = parse_duration_to_seconds(item.get("contentDetails", {}).get("duration", ""))
        if not _is_valid(kind, item, seconds, cand["fallback"]):
            continue
        per_group.setdefault((cand["channelId"], kind), []).append(_build_record(kind, item, seconds))

    limits = {"videos": VIDEOS_PER_CHANNEL, "shorts": SHORTS_PER_CHANNEL}
    result: dict[str, list[dict]] = {k: [] for k in kinds}
    for (channel_id, kind), recs in per_group.items():
        recs.sort(key=lambda r: r["uploadDate"] or "", reverse=True)
        result[kind].extend(recs[:limits[kind]])

    # phase 4: comments, only for videos we have not already fetched them for
    now_iso = datetime.now(timezone.utc).isoformat()
    for kind, recs in result.items():
        for rec in recs:
            old = known.get(kind, {}).get(rec["videoId"])
            if old and old.get("commentsFetchedAt"):
                rec["comments"], rec["commentsFetchedAt"] = old.get("comments", []), old["commentsFetchedAt"]
                continue
            if kind == "shorts" and not COMMENTS_FOR_SHORTS:
                continue
            if exhausted:
                continue
            try:
                rec["comments"] = fetch_comments(client, rec["videoId"])
                rec["commentsFetchedAt"] = now_iso
            except QuotaExhausted:
                exhausted = True

    # phase 5: channel names / logos (one batched call)
    wanted = sorted({r["channelId"] for recs in result.values() for r in recs if r.get("channelId")})
    info: dict[str, dict] = {}
    if wanted and not exhausted:
        try:
            info = fetch_channel_info(client, wanted)
        except QuotaExhausted:
            exhausted = True
    for recs in result.values():
        for rec in recs:
            ch = info.get(rec["channelId"], {})
            rec["channelLogo"] = ch.get("logo", "")
            if ch.get("title"):
                rec["channelName"] = ch["title"]

    return result, exhausted


# ── STORAGE (sharded dataset) ─────────────────────────────────────────────────

def load_existing(path: Path) -> list[dict]:
    """Read a saved file: the {_meta, data} envelope, or a legacy bare list."""
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("%s is unreadable — treating as empty", path)
        return []
    data = raw.get("data") if isinstance(raw, dict) else raw
    return [r for r in (data or []) if isinstance(r, dict) and r.get("videoId")]


def shard_month(rec: dict) -> str:
    ts = rec.get("uploadDate") or ""
    return ts[:7] if re.match(r"^\d{4}-\d{2}", ts) else "unknown"


def shard_path(kind: str, month: str) -> Path:
    return SHARD_DIRS[kind] / f"{month}.json"


def months_since(since: datetime) -> list[str]:
    now = datetime.now(timezone.utc)
    y, m, out = since.year, since.month, []
    while (y, m) <= (now.year, now.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def load_known(kinds: list[str], days_back: int) -> dict[str, dict[str, dict]]:
    """Already-stored records inside the look-back window (used to skip repeat comment calls)."""
    months = months_since(datetime.now(timezone.utc) - timedelta(days=days_back))
    return {
        k: {r["videoId"]: r for mth in months for r in load_existing(shard_path(k, mth))}
        for k in kinds
    }


def merge(existing: list[dict], new: list[dict], max_keep: int = MAX_SHARD_ITEMS,
          prefer_existing: bool = False) -> list[dict]:
    by_id = {r["videoId"]: r for r in existing}
    for rec in new:
        old = by_id.get(rec["videoId"])
        if old is None:
            by_id[rec["videoId"]] = rec
        else:
            by_id[rec["videoId"]] = {**rec, **old} if prefer_existing else {**old, **rec}
    merged = sorted(by_id.values(), key=lambda r: r.get("uploadDate") or "", reverse=True)
    if len(merged) > max_keep:
        logger.warning("shard has %d items — keeping the newest %d (raise MAX_SHARD_ITEMS if intended)",
                       len(merged), max_keep)
    return merged[:max_keep]


def save_kind(kind: str, new: list[dict], dry_run: bool = False, prefer_existing: bool = False) -> bool:
    """
    Merge `new` into the month shards it belongs to.  Only shards whose content actually
    changed are written (no noisy commits).  Returns True if any file was written.
    """
    by_month: dict[str, list[dict]] = {}
    for rec in new:
        by_month.setdefault(shard_month(rec), []).append(rec)

    changed = False
    for month, recs in sorted(by_month.items()):
        path = shard_path(kind, month)
        existing = load_existing(path)
        merged = merge(existing, recs, prefer_existing=prefer_existing)
        if merged == existing:
            continue
        added = len({r["videoId"] for r in merged} - {r["videoId"] for r in existing})
        if dry_run:
            logger.info("[%s] DRY RUN: %s would have %d items (%d new)", kind, path.name, len(merged), added)
            continue
        if safe_write(str(path), merged, source=SOURCE_TAG):
            changed = True
            logger.info("[%s] %s: %d items (%d new)", kind, path.name, len(merged), added)
    if not changed and not dry_run:
        logger.info("[%s] no changes", kind)
    return changed


def _scan_shards(kind: str) -> list[dict]:
    out = []
    d = SHARD_DIRS[kind]
    if d.is_dir():
        for p in d.glob("*.json"):
            recs = load_existing(p)
            dates = [r["uploadDate"] for r in recs if r.get("uploadDate")]
            out.append({
                "month": p.stem, "file": f"{kind}/{p.name}", "count": len(recs),
                "bytes": p.stat().st_size, "newest": max(dates, default=None), "oldest": min(dates, default=None),
            })
    # newest month first; the catch-all "unknown" shard goes last
    out.sort(key=lambda s: "" if s["month"] == "unknown" else s["month"], reverse=True)
    return out


def rebuild_index(dry_run: bool = False) -> None:
    """Rewrite index.json (manifest) and latest.json (newest items) from the shards on disk."""
    index: dict[str, Any] = {"layout": "sharded-by-month", "latest_file": "latest.json"}
    latest: dict[str, list] = {}
    for kind in ("videos", "shorts"):
        shards = _scan_shards(kind)
        newest = [s["newest"] for s in shards if s["newest"]]
        oldest = [s["oldest"] for s in shards if s["oldest"]]
        index[kind] = {
            "total": sum(s["count"] for s in shards),
            "newest": max(newest, default=None),
            "oldest": min(oldest, default=None),
            "shards": shards,
        }
        items: list[dict] = []
        for s in shards:                                  # newest month first
            if len(items) >= LATEST_COUNT:
                break
            items.extend(load_existing(OUTPUT_DIR / s["file"]))
        items.sort(key=lambda r: r.get("uploadDate") or "", reverse=True)
        latest[kind] = items[:LATEST_COUNT]

    if dry_run:
        logger.info("DRY RUN: index would list %d videos / %d shorts",
                    index["videos"]["total"], index["shorts"]["total"])
        return
    safe_write(str(INDEX_FILE), index, source=SOURCE_TAG)
    safe_write(str(LATEST_FILE), latest, source=SOURCE_TAG)
    logger.info("index.json + latest.json updated (%d videos / %d shorts in the dataset)",
                index["videos"]["total"], index["shorts"]["total"])


def import_legacy(path: Path, kind: str, dry_run: bool = False) -> int:
    """
    Load an old single-file JSON (bare list or {_meta,data}) into the sharded dataset.
    Items already in the dataset win over the imported copy.  Returns how many were read.
    """
    records = load_existing(path)
    if not records:
        logger.error("Nothing to import from %s (missing, empty or not a video list)", path)
        return 0
    label = "short" if kind == "shorts" else "video"
    for r in records:
        r.setdefault("kind", label)
    logger.info("Importing %d %s from %s", len(records), kind, path)
    save_kind(kind, records, dry_run=dry_run, prefer_existing=True)
    rebuild_index(dry_run=dry_run)
    return len(records)


# ── ENTRY POINT ───────────────────────────────────────────────────────────────

def run(
    only: Optional[str] = None,
    channels: Optional[list[str]] = None,
    days_back: int = DAYS_BACK,
    dry_run: bool = False,
) -> int:
    """Returns a process exit code (0 = ok, 1 = no API key configured)."""
    keys = load_keys()
    if not keys:
        logger.error("No API key: set YOUTUBE_API_KEYS (comma-separated) or YOUTUBE_API_KEY")
        return 1

    kinds = [only] if only else ["videos", "shorts"]
    channel_ids = channels or CHANNEL_IDS
    client = YouTubeClient(keys)
    logger.info("Fetching %s from %d channels with %d key(s)", " + ".join(kinds), len(channel_ids), len(keys))

    known = load_known(kinds, days_back)
    new, exhausted = collect(client, channel_ids, kinds, days_back, known)

    if exhausted:
        logger.error("All API keys are out of quota — saving what was collected so far")
    changed = False
    for kind in kinds:
        logger.info("[%s] %d valid videos found this run", kind, len(new[kind]))
        changed |= save_kind(kind, new[kind], dry_run=dry_run)
    if not dry_run and (changed or not INDEX_FILE.exists()):
        rebuild_index()
    logger.info("Done — %d API calls", client.calls)
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="Collect football highlight videos and Shorts from YouTube.")
    ap.add_argument("--only", choices=["videos", "shorts"], help="only one kind (default: both)")
    ap.add_argument("--channel", action="append", metavar="UC_ID",
                    help="restrict to this channel id (repeatable); default: the configured list")
    ap.add_argument("--days", type=int, default=DAYS_BACK, help=f"look back N days (default {DAYS_BACK})")
    ap.add_argument("--dry-run", action="store_true", help="fetch and report, but do not write files")
    ap.add_argument("--import", dest="import_path", metavar="FILE",
                    help="import an old single-file videos JSON into the sharded dataset (no API key needed)")
    ap.add_argument("--kind", choices=["videos", "shorts"], default="videos",
                    help="what --import contains (default: videos)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    if args.import_path:
        sys.exit(0 if import_legacy(Path(args.import_path), args.kind, args.dry_run) else 1)
    sys.exit(run(only=args.only, channels=args.channel, days_back=args.days, dry_run=args.dry_run))


if __name__ == "__main__":
    main()
