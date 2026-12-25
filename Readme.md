# GOAL4U-DATA

Automated football data pipeline that powers [GOAL4U](https://github.com/gowrapavan/goal4u).
Python workers on GitHub Actions collect matches, stats, player profiles and
highlight videos, then publish them as static JSON. The frontend never calls
the upstream APIs or sees an API key.

## Highlights
- 9 competitions, including the top five European leagues and the Champions League
- 11 workflows (scheduled and manual), staggered to respect a shared API rate limit
- Incremental updates: finished match stats are never fetched twice
- Failed or empty player pages never overwrite good data
- Video data sharded by month so no file grows without bound

**Stack:** Python, GitHub Actions, curl_cffi, Playwright
---

## What It Does

```
football-data.org API        ──┐
  Matches, standings,          │
  scorers, teams               │   Python workers
                               │   (scheduled GitHub Actions)
365scores via koora-l        ──┤
  Possession, xG, shots,       │──▶  JSON files committed to the repo  ──▶  Your frontend
  events, lineups, ratings,    │       data/   public/   stream-data/
  heat maps, shot maps         │
                               │
transfermarkt.co.in          ──┤
  Market values, trophies,     │
  player profiles, history     │
                               │
stream sites (4 scrapers)    ──┘
  Live-stream links
```

No rate limits hit by your frontend. No API key exposed. The upstream sources are called on a schedule by automated workers — your UI reads pre-built JSON files.

---

## Data Sources

| Source | What it provides | How it runs |
|---|---|---|
| football-data.org | Matches, standings, scorers, teams, squads | GitHub Actions: live audit every 30 min, recent audit every 6 h, full sync daily, standings/scorers weekly, teams weekly–monthly |
| 365scores (via koora-l) | In-match stats, xG, events, lineups with ratings, per-player stats, heat maps, shot maps, headshots | `workers/stats365.py`, hourly during match hours; matches stored as `"full time"` are never fetched again |
| transfermarkt.co.in | Market values, trophies, player bios, league history | Yearly full refresh (July 1) + manual runs |
| Stream sites (sportsonline, fabor-tv, koraa.club, yallashots) | Live stream links per match | `stream-scraping/`, every 30 min |
| YouTube Data API v3 | Highlight videos + Shorts from club / league channels (metadata, thumbnails, embed links, top comments) | `workers/fetch_videos.py`, every 6 h |

---

## Supported Competitions

| Code | Competition | Country |
|---|---|---|
| `PL` | Premier League | England |
| `PD` | La Liga | Spain |
| `BL1` | Bundesliga | Germany |
| `SA` | Serie A | Italy |
| `FL1` | Ligue 1 | France |
| `CL` | UEFA Champions League | Europe |
| `ELC` | Championship | England |
| `WC` | FIFA World Cup | International |
| `EC` | UEFA Euro | Europe |

> The Transfermarkt league scraper covers `PL`, `PD`, `BL1`, `SA`, `FL1` only. Cup/national-team Transfermarkt data (`CL`, `EURO`, `WC`) is available through `tm_scraper/cup_runner.py` (manual).

---

## Folder Structure

```
data/
├── 2026-2027/                          ← current league season (folder name follows config.py)
│   └── {CODE}/                         ← one folder per league competition code
│       ├── competitionInfo.json
│       ├── matches.json
│       ├── standing.json
│       ├── topScorer.json
│       ├── teams.json
│       ├── match_map.json              ← football-data match id → 365scores game id (internal)
│       ├── stats.json                  ← match stats, keyed by football-data match id
│       └── match_details/{id}.json     ← only with --split-details
│
├── world-cup/world-cup-2026/           ← World Cup: competitionInfo, matches, teams, standing, scorers
├── euros/euro-2024/                    ← UEFA Euro: same 5 files
│
├── player_map_365.json                 ← 365scores athlete id ↔ football-data player id (auto-built)
├── player_overrides_365.json           ← optional manual fixes to the map above
├── team_overrides_365.json             ← optional manual team-id fixes
├── headshots_365.json                  ← headshot download manifest
├── id_registry.json                    ← synthetic ids for cup/national teams with no football-data id
│
├── league_info/                        ← Transfermarkt league-level data
│   └── {CODE}/                         ← PL, PD, SA, BL1, FL1 (+ CL, EURO, WC via cup_runner)
│       ├── league_metadata.json
│       ├── top_scorers.json
│       ├── successful_players.json
│       ├── all_champions.json
│       ├── championship_managers.json
│       ├── market_values.json
│       └── players_of_year.json
│
├── team_informations/                  ← Transfermarkt team data
│   └── {team_id}/
│       ├── team_metadata.json
│       └── {season}-squad.json
│
└── player_information/                 ← Transfermarkt player profiles
    └── {player_id}.json                ← keyed by football-data.org player ID

public/
├── headshot/{player_id}.png            ← 365scores headshots, football-data player id
└── assets/
    ├── player_images/{player_id}.jpg   ← Transfermarkt portraits
    └── trophies/{trophy_safe_name}.jpg

data/videos/                            ← sharded dataset (no file grows without bound)
├── index.json                          ← manifest: totals + list of shards per kind
├── latest.json                         ← newest 60 videos + 60 shorts (fast first load)
├── videos/2026-12.json                 ← highlight videos, one file per upload month
└── shorts/2026-12.json                 ← YouTube Shorts, one file per upload month

stream-data/                            ← written by stream-scraping/ (gitignored locally, force-added by CI)
├── sportsonline.json  fabortv.json  kooraclub.json  yallashots.json
└── hd_streams.json                     ← direct .m3u8 links collected from all sources
```

Files are created the first time the matching worker runs, so a fresh clone has none of `data/` or `public/`.

---

## Quick Start

```bash
git clone https://github.com/gowrapavan/goal4u-data.git
cd goal4u-data
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # put your real key in .env (gitignored — never commit it);
                                # it is loaded automatically via python-dotenv.
                                # Or skip the file: export FOOTBALL_DATA_API_KEY=your_key_here

# Full pipeline — football-data + Transfermarkt for the current season
python main.py

# Leagues only, no tournaments
python main.py --skip worldcup euro

# Single competition
python main.py --competition PL --only matches

# Transfermarkt enrichment only
python main.py --only tm_scraper

# World Cup only
python main.py --only worldcup

# Match stats (needs matches.json + teams.json to exist first)
python -m workers.stats365 --competition PL

# YouTube videos + Shorts (needs YOUTUBE_API_KEYS in .env)
python -m workers.fetch_videos                  # add --only shorts, --channel UC..., --dry-run

# Stream links (separate project)
cd stream-scraping && python main.py
```

---

## Pipeline Steps — `main.py` (in order)

| Step | What it does | Output |
|---|---|---|
| `competitions` | League metadata, standings, scorers | `competitionInfo.json`, `standing.json`, `topScorer.json` |
| `teams` | Club squads and coach data | `teams.json` |
| `tm_scraper` | Transfermarkt enrichment (market values, trophies, bios) | `league_info/`, `team_informations/`, `player_information/` + image assets |
| `matches` | Fixtures and results | `matches.json` |
| `worldcup` | All World Cup data (self-contained) | `data/world-cup/world-cup-{year}/` |
| `euro` | All UEFA Euro data (self-contained) | `data/euros/euro-{year}/` |
| `videos` | YouTube highlight videos + Shorts (skipped with a warning if no YouTube key is set) | `data/videos/` (index, latest, monthly shards) |

`main.py` does **not** run match stats or stream scraping — those are separate entry points (below). `tm_scraper` needs `teams.json` on disk first so it can resolve football-data player IDs.

### Entry points outside `main.py`

| Command | What it does |
|---|---|
| `python -m workers.audit_matches --tag matches --mode live\|recent\|all` | Re-fetch only stale / live / postponed matches |
| `python -m workers.audit_matches --tag competition-stats` | Refresh standings + scorers |
| `python -m workers.fetch_matches` | Full-season fetch for every league (7 API calls) |
| `python -m workers.fetch_worldCup --mode audit` / `python -m workers.fetch_Euro --mode audit` | Incremental tournament refresh |
| `python -m workers.stats365 [--competition CODE] [--mode all\|map\|stats\|images\|remap]` | Match stats, player ids, headshots |
| `python -m workers.fetch_videos [--only videos\|shorts] [--channel UC_ID] [--days N] [--dry-run]` | YouTube highlight videos + Shorts (sharded dataset) |
| `python -m workers.fetch_videos --import FILE [--kind videos\|shorts]` | Load an old single-file videos JSON into the dataset |
| `python -m tm_scraper.runner --players-only [--older-than DAYS] [--limit N] [--player-ids ID …] [--no-trophies] [--workers N]` | Refresh **only** the existing player profiles + trophies (see below) |
| `python -m tm_scraper.cup_runner --competition CL\|EURO\|WC --season <saison_id>` | Cup + national-team Transfermarkt data (manual) |
| `python -m tm_scraper.scrape_transfermarkt` | Top-25 most valuable players snapshot (manual) |
| `cd stream-scraping && python main.py [--only SOURCE]` | Stream links |

### Transfermarkt scraper in one minute

`python main.py --only tm_scraper` runs, per league: **(1)** build id indexes from every `teams.json` on disk → **(2)** the 7 league-info pages → **(3)** the league's team list page → **(4)** each team page (metadata, trophies, squad links) → **(5)** each player of that team, matched *by name* to a squad link, then profile + trophies pages → `data/player_information/{football-data id}.json`. Files that already hold data are skipped unless `--fullscrape` is given. Because every player is discovered through step 3→4, **if the league team list page fails, no player is updated** — even for players already on disk.

To update only players, skip all of that. Each player file stores its own `tm_url`, so:

```bash
python -m tm_scraper.runner --players-only                       # every player file on disk
python -m tm_scraper.runner --players-only --older-than 7 --limit 300   # the 300 stalest, if not updated in 7 days
python -m tm_scraper.runner --players-only --player-ids 3188 3326       # specific players
```

It never touches `league_info/` or `team_informations/`, never overwrites good data with a failed or empty page, and refreshes the stalest files first. A player is only updated if **both** its profile and trophies pages were fetched; otherwise the file is left untouched (never half-fresh) and retried on the next run, stalest first (a trophies page that returns 404 is fine — the old trophies are kept). Every failure prints its reason, e.g. `(direct: HTTP 403; proxy: ProxyError)`. A page that returns HTTP 404/410 is reported as "page gone" and skipped immediately (no retries, no proxy, no browser); it does not count as a block. It stops early (exit code 1) if the first 15 requests all fail, or if 30 in a row fail after earlier successes (Transfermarkt is probably rate-limiting you — wait, or lower `--workers`, then re-run the same command; it resumes with the stalest files). Portraits are only downloaded if missing. Keep `--workers` modest (default 6) — it is one IP talking to Transfermarkt.

Values in a local `.env` (including `WEBSHARE_PROXY_URL`) are loaded automatically, so a proxy set there is used. **Locally you need** `pip install -r requirements.txt` in the same Python you run it with (`curl_cffi` does the fetching; Playwright is only a slow last-resort fallback). If `curl_cffi` is missing, the scraper now says so once, with the exact command to fix it.

---

## Automation (`.github/workflows/`)

| Workflow | Schedule (UTC) | Runs |
|---|---|---|
| `matches-live-audit` | every 30 min | `audit_matches --tag matches --mode live` |
| `matches-recent-audit` | every 6 h (`:00`) | `audit_matches --tag matches --mode recent` |
| `matches-full-sync` | daily 03:30 | `fetch_matches` |
| `competition-stats-audit` | Mondays 04:15 | standings + scorers |
| `teams-sync` | `05:15` — Mondays in Jan and Jul–Sep, 1st of the month otherwise | teams + competition info |
| `worldcup-sync` | every 6 h (`:15`) | `fetch_worldCup --mode audit` |
| `euro-sync` | every 6 h (`:45`) | `fetch_Euro --mode audit` |
| `stats365` | hourly 11:00–23:00, every 3 h overnight | `workers.stats365` (50-minute slices that resume) |
| `sync_stream_scraping` | every 30 min | `stream-scraping/main.py` |
| `videos-sync` | every 6 h (`:25`) | `workers.fetch_videos` |
| `tm-scraper-yearly` | July 1, 03:00 | full Transfermarkt refresh (current season) |
| `tm-scraper-manual` | manual | Transfermarkt scrape with chosen season / leagues |

The workflows that call football-data.org are deliberately staggered (`:00/:30`, `:15`, `:45`) because they share one API key limited to 10 requests per minute. Every workflow commits its changes back to the branch with a retry-and-rebase loop.

**Repository secrets:** `FOOTBALL_DATA_API_KEY` (required), `WEBSHARE_PROXY_URL` (optional proxy fallback for Transfermarkt and 365scores), `YOUTUBE_API_KEYS` (optional, comma-separated; enables `videos-sync`).

---

## Videos & Shorts (`data/videos/`) — a sharded dataset

Videos accumulate forever, so they are **not** kept in one ever-growing JSON (that eventually hits GitHub's file-size limits and makes the frontend download megabytes just to show a feed). Instead:

| File | What it is | Size |
|---|---|---|
| `latest.json` | `{ "videos": [60 newest], "shorts": [60 newest] }` — load this for a home feed | a few hundred KB |
| `index.json` | manifest: per kind `total`, `newest`, `oldest` and a `shards` list (`month`, `file`, `count`, `bytes`), newest month first | tiny |
| `videos/YYYY-MM.json`, `shorts/YYYY-MM.json` | every item uploaded in that month | usually well under 1 MB per month |

A month file is only rewritten while that month is current; older months never change, so git history stays small too. To browse the archive, read `index.json`, then fetch the shards you need (e.g. `…/data/videos/videos/2026-11.json`).

Every file uses the standard `{ "_meta": {...}, "data": ... }` envelope. Each item in a shard:

```json
{
  "videoId": "abc123",
  "kind": "video",                       // "short" for Shorts
  "title": "...",
  "uploadDate": "2026-12-10T18:00:00Z",
  "channelId": "UC...", "channelName": "...", "channelLogo": "https://...",
  "duration": 312,                       // seconds
  "thumbnail": "https://...",
  "tags": ["..."],
  "viewCount": 120000, "likeCount": 4300,
  "watchUrl": "https://www.youtube.com/watch?v=abc123",
  "embedUrl": "https://www.youtube.com/embed/abc123?enablejsapi=1&...",
  "shortsUrl": "https://www.youtube.com/shorts/abc123",   // Shorts only
  "comments": [ { "author": "...", "text": "...", "likeCount": 3, "publishedAt": "..." } ]  // videos only
}
```

**Moving an old single-file `videos.json` into the dataset** (no API key needed; existing items are never overwritten):

```bash
python -m workers.fetch_videos --import path/to/old/videos.json            # videos
python -m workers.fetch_videos --import path/to/old/shorts.json --kind shorts
```

How it works, and what to tune (constants at the top of `workers/fetch_videos.py`):

- It reads each channel's *playlists* (`UULF…` long-form, `UUSH…` Shorts) instead of `search.list`, so a run costs roughly 4 quota units per channel instead of ~100. If a channel has no such playlist it falls back to the all-uploads playlist and classifies by duration.
- Only embeddable, public, non-live videos are kept. Videos must contain "highlight" in the title/description (`VIDEO_TITLE_KEYWORDS`; set to `[]` to disable). Per run it keeps the newest `VIDEOS_PER_CHANNEL` (1) and `SHORTS_PER_CHANNEL` (2) per channel. Nothing is ever deleted; `MAX_SHARD_ITEMS` (3000 per month-file) is only a safety valve.
- Keys are rotated automatically when one hits its daily quota; if all do, whatever was collected is still saved. Comments are fetched once per new video. Only files whose content changed are rewritten.
- It stores metadata and embed links only; it does not download video files.

---

## Documentation

| Document | What's in it |
|---|---|
| [`docs/frontend-guide.md`](docs/frontend-guide.md) | Every JSON file explained with example payloads, field tables and UI gotchas (see the update note at its top about the stats source) |
| [`docs/tm_scraper_guide.md`](docs/tm_scraper_guide.md) | Transfermarkt scraper output: all files, image paths, player profile shape, how to look up by player ID |
| [`docs/tm_ui_developer_guide.md`](docs/tm_ui_developer_guide.md) | Using the Transfermarkt data from a UI |
| `GOAL4U_API_DESIGN.docx` | API design notes |

---

## Configuration (`config.py`)

| Setting | Default | What it controls |
|---|---|---|
| `LEAGUE_COMPETITIONS` | `["PL","PD","BL1","FL1","SA","CL","ELC"]` | Add a code here to track a new league |
| `TOURNAMENT_YEARS["WC"]` | `2026` | World Cup output folder year |
| `TOURNAMENT_YEARS["EC"]` | `2024` | Euro output folder year |
| `_NEW_SEASON_FROM_MONTH` | `6` (June) | Month at which "current season" flips to the next year — **used by every worker, including `stats365`** |
| `SCORERS_LIMIT` | `10` | How many top scorers to store per competition |

`stats365` also has an optional `S365_COMPETITION` map (only `SA` is pre-filled; other leagues are auto-discovered on first run and cached in `match_map.json`).

---

## Code Map

```
main.py                    orchestrator for the football-data + Transfermarkt steps
config.py                  competitions, tournament years, season rollover
workers/                   football-data.org workers, audit engine, stats365, fetch_videos, shared utils / cf_fetcher
tm_scraper/                Transfermarkt scraper (league runner, cup runner, parsers, id registry)
stream-scraping/           independent stream-link scraper (own main.py, core/, scrapers/)
scripts/run_tm_scraper.sh  loop driver used by the Transfermarkt workflows
```

`tm_scraper/utils.py` and `tm_scraper/cf_fetcher.py` are thin re-exports of the `workers/` versions — edit the `workers/` files.
