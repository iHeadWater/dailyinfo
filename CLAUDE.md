# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

DailyInfo is an automated research intelligence aggregation and push system for AI for Science researchers. It collects RSS feeds, scrapes websites, and queries APIs, then uses DeepSeek (Zhipu GLM as fallback) to generate Chinese-language summaries pushed to Discord channels.

**Core pipeline**: FreshRSS/API/OpenReview collection -> AI summary generation -> canonical PublicationBundle + legacy Markdown -> Discord push / Web publish + archive

**Design principles**: Configuration-driven (`config/sources.json`) + idempotent CLI + self-hosted container scheduling (`compose.yml`, supercronic + `deploy/crontab.*`). The container scheduler owns the daily `run`/`push` jobs; Web publishing runs as a host-side dailyinfo launchd task (`deploy/launchd/`, 07:40) because it needs Node 22/npm and git push credentials. External cron / agent runtimes remain supported for custom setups. Optional integration with myopenclaw is documented in `docs/agent-config.md`; dailyinfo itself has no runtime dependency on it.

## Tech Stack

- Python 3.10+, package manager: uv (primary) / pip (fallback)
- CLI: Click 8+
- RSS: FreshRSS (Docker/SQLite, `restart: unless-stopped`, started by the self-hosted compose stack)
- AI: DeepSeek official API, primary `deepseek-flash` (fallback: Zhipu official API `glm-5.3-flash`)
- Push: Discord Bot API via `requests`
- Docs: MkDocs Material (GitHub Pages)
- Lint: Ruff, Format: Black, Test: pytest 8+

## Common Commands

```bash
# Install
uv sync --python python3 && uv pip install -e .
dailyinfo install                # Validate .env + create workspace dirs + install deps

# Run pipelines (idempotent - skips sources with today's briefing)
dailyinfo run                    # All 7 pipelines
dailyinfo run -p 1               # Pipeline 1: papers
dailyinfo run -p 2               # Pipeline 2: AI news
dailyinfo run -p 3               # Pipeline 3: arXiv
dailyinfo run -p 4               # Pipeline 4: code trending
dailyinfo run -p 5               # Pipeline 5: university news
dailyinfo run -p 6               # Pipeline 6: conference submissions
dailyinfo run -p 6 --source openreview_iclr_2027  # One conference source
dailyinfo run -p 7               # Pipeline 7: funding notices (no Discord sink)
dailyinfo run -f all             # Force regenerate all sources
dailyinfo run -f arxiv_cs_ai    # Force regenerate one source

# Self-hosted scheduler (inside the compose stack)
docker compose up -d             # fresh host: freshrss + scheduler + MCP
docker compose up -d freshrss scheduler  # collection + Discord only
docker compose exec scheduler python -m scripts.scheduler status
docker compose exec scheduler python -m scripts.scheduler healthcheck

# Host-side Web publishing (macOS; Node 22/npm/git live on the host)
./deploy/launchd/install-web-publish.sh
./deploy/launchd/uninstall-web-publish.sh

# Push to Discord
dailyinfo push                   # Today's briefings (includes conference digest)
dailyinfo push -c conference     # Conference one-line digest only
dailyinfo push -d 2026-04-22    # Specific date

# Resume one failed source into today's briefing (papers/ai_news/arxiv only)
dailyinfo resume -c papers -s nature

# Other
dailyinfo status                 # Show today's briefing/pushed counts
dailyinfo start/stop/restart     # FreshRSS Docker container
dailyinfo logs                   # Tail execution log
dailyinfo clean-cache            # Delete FreshRSS cache files older than 24h
dailyinfo clean-cache --dry-run  # Preview what would be deleted

# ⚠️ PDF 下载、Zotero 入库、NotebookLM 简报 已迁移至 mylibrary (D:\code\mylibrary)
# dailyinfo 不再提供 download-pdf / zotero_sync / zotero-notebooklm 命令。
# 相关能力在 mylibrary 仓库: skills/download-pdf, hydrolitagent/literature/{download_pdf,zotero_sync,zotero_notebooklm}.py

# Direct script execution (no install needed)
python3 scripts/run_pipelines.py [--pipeline N] [--force SOURCE|all]
python3 scripts/push_to_discord.py [--date YYYY-MM-DD]

# Testing
uv run pytest                    # All tests
uv run pytest tests/test_paths.py  # Single file

# Lint & format
ruff check .
black .

# Docs
python3 scripts/build_docs.py    # Generate pages from sources.json + README
uv run mkdocs serve              # Local preview
```

## Architecture

### Seven Pipelines

| Pipeline | Sources | Output |
|----------|---------|--------|
| 1 | Papers (30+ journals, Chinese water journals via RSS + scrape/API) | `papers/` |
| 2 | AI News (Latent Space AINews via RSS with deep-content) | `ai_news/` |
| 3 | arXiv CS.AI (RSS, up to 500 articles) | `arxiv/` |
| 4 | GitHub Trending (scrape), HuggingFace (API) | `code/` |
| 5 | DLUT university sites (scrape + API) | `resource/` |
| 6 | OpenReview submissions (ICLR 2027, ICML 2027, NeurIPS 2026) | `briefings/conference/` + `conference/conference.sqlite3` |
| 7 | Government funding notices (NSFC / MOST via RSSHub; DLUT scidep detail pages) | `funding/` ledger + `briefings/funding/` + canonical `funding-YYYY-MM-DD` |

Each pipeline is independent — a failure in one does not affect the others. Common processing logic (fetch → batch → AI → merge → save) is shared via `_process_regular_source()`.

Pipeline 6 is deliberately different: it ingests **submission metadata and public replies** into `$DAILYINFO_DATA_ROOT/conference/conference.sqlite3`, writes a **deterministic markdown listing** plus an **optional AI Chinese briefing** for review-bearing events to `briefings/conference/`, and pushes a **compact one-line-per-paper digest** (not the detailed file) to the conference channel. The conference channel falls back to `DISCORD_CHANNEL_AI_NEWS`; when nothing is pending it sends one no-update notice. It does not use `DataSource`/`Item`/the canonical `PublicationStore`; `conference_sync.py` paginates OpenReview and commits each page with its cursor in one transaction, advancing the source watermark only after a complete scan.

Conference statistics (`dailyinfo conference-stats`, issue #106) is a separate
stage in the same pipeline: a `virtual_program_json` provider fetches a venue's
program JSON **directly** (not through FreshRSS/RSSHub; the same direct-input
family as `openreview_provider.py`), dedupes accepted main-track papers by
real OpenReview forum id (falling back to the feed uid when an event row omits
`paper_url` or carries a virtual event alias id), resolves affiliations against `config/institution_aliases.json`,
and writes append-only `archive_*` tables (schema v4) to the same
`conference.sqlite3`. Unmapped affiliations are stored with `unmapped=1` and shown
separately, never in canonical rankings. `conference` is now a canonical
publication category: the briefing is `conference-{publication_date}` (normally
the snapshot date; a timeline switch-back reuses the latest briefing date; not
Discord), features only the event-date-latest conference, and skips unchanged
content fingerprints; the MCP reads the archive-only mirror at
`conference/stats/conference_stats.sqlite3` through six `generated`-mode tools.
The stats-enabled sources are `openreview_neurips_2026`, `iclr_2026_stats` and
`icml_2026_stats`; the last two are `stats_only` sources over the ICLR/ICML 2026
virtual-site program JSON and do not run OpenReview review sync.
Existing submission/review tables are untouched by a stats failure. Event rows
for one paper are merged by real forum id and feed `uid`; virtual event alias
ids such as `2026-Oral--...` are not paper identities, so they merge with the
real forum row through `uid` and `source_url` keeps the real forum URL. If a
`uid` belongs to multiple real forum papers, an alias or missing-forum row
cannot be attached safely and the run fails rather than emitting a phantom
paper. An alias row with no real forum partner also fails; it never becomes a
uid-only paper or supplies `source_url`. A
missing `topic` or conflicting event topics resolve to the row whose `eventtype`
matches the winning presentation; title and author/affiliation metadata also
come from the winning-presentation row. Conflicts between rows that share the
winning presentation still fail the snapshot. `archive_aliases.curated=1` means
a direct curated-table hit; mappings derived by the documented
subunit/composite rules keep `curated=0`.

Reviews use `details=replies` on the same submission page (no per-forum requests). Only replies whose `readers` contain `everyone` are stored, in the `reviews` table plus a derived `paper_review_summary`. The first review run stores a one-time sample of the latest `reviews.sample_limit` submissions (default 50) and then sets `reviews_watch_from_ms`; subsequent incremental and weekly rescan passes use that cutoff, so historical reviews before it are never backfilled. `reviews.max_pages_per_run` pauses a run with a resumable cursor, and `reviews.request_interval_seconds` spaces page requests.

Each source must declare `reviews.rating_options`: ICLR 2027 is `1..4` (observed), ICML 2027 is `1..6` and NeurIPS 2026 is `1..10` (provisional, from the published review forms; verify against the live invitation when the venue opens). Without a scale, raw ratings are still stored but `paper_review_summary.rating_count` stays 0 and the derived signals are disabled. The review extractor also accepts `recommendation` and `overall_recommendation` when a venue names its score field that way.

The optional AI layer is `conference_defaults.ai_briefing`: `enabled` (default true), `include_new_submissions` (default false, so a plain new submission stays in the deterministic listing), `max_events_per_briefing` and `max_batches_per_run` (cost caps), `max_tokens`, `max_review_chars`, `max_abstract_chars`, `max_reviews_per_paper`, `max_attempts`, and `seed_limit`. It is driven by the `events` table: `REVIEWS_CHANGED`, `DECISION_CHANGED`, `AUTHOR_RESPONSE_CHANGED`, status changes and similar events queue a paper; `PAPER_DISCOVERED` queues it only when `include_new_submissions` is true or the snapshot already carries public reviews. The first AI-enabled run seeds up to `seed_limit` papers that already have reviews or a decision. `render_pending_events()` calls the same `run_pipelines.call_ai` (DeepSeek primary, GLM fallback) and writes `{source}_ai_{batch_hash}.md`; a model failure splits the batch, retries the single event, and marks it `failed` after `max_attempts`. Failures never change the ingestion watermark. `conference_digest.py` turns those detailed files into the compact Discord digest, caching one-line summaries in `*.md.digest.json`; delivered detailed files and sidecars move to `pushed/conference/`.

Pipeline 7 (funding) keeps a ledger at `$DAILYINFO_DATA_ROOT/funding/funding_notices.json` keyed by canonical notice URL. It re-renders **all unexpired notices every day** (day counts shrink until expiry) and only calls the model for URLs the ledger has not successfully extracted. `briefings/funding/funding_briefing_{DATE}.md` is the human-readable copy; the canonical `funding-{DATE}` bundle is what MCP and the web publisher read. It deliberately has **no Discord sink**. Extraction failures retry up to `MAX_EXTRACT_ATTEMPTS`; a first-extraction failure inserts a non-empty placeholder summary so the canonical bundle still validates. `funding_health.py` warns in the briefing after 3 consecutive successful-but-empty fetches, and after 3 consecutive fetch failures; a successful fetch resets both streaks, and entries for unsubscribed sources are dropped. SSO/CAS login links are never notice identities: they are skipped at collection and existing login-keyed ledger rows are dropped on the next run. The ledger also stores each notice's source publish date (`published`); an undated notice is live for 30 days from that date and is then excluded from the briefing, the canonical bundle and the MCP default view (the ledger keeps it, and `include_expired=true` still returns it), so a daily re-render cannot keep replaying month-old guides. The clock falls back to `first_seen` when the source date is missing or unparseable; failed or skipped extractions are never aged out, because their missing deadline was never learned. The read-only MCP exposes `dailyinfo_list_funding_notices` (generated mode only) with typed `deadline` / `days_left`; existing `list_briefings`/`get_briefing` also cover `categories=["funding"]`.

### Data Flow

1. **Collection**: FreshRSS for RSS; `datasource.py` handles scraping/API; `openreview_provider.py` + `conference_sync.py` handle conference submissions
2. **Processing** (`run_pipelines.py`): Fetch -> format -> call DeepSeek AI with prompt templates -> validate into canonical `PublicationBundle` + save legacy markdown to `~/.myagentdata/dailyinfo/briefings/{category}/`
3. **Conference store** (`conference_store.py`): SQLite is the durable record and queue; the deterministic listing is rendered from pending rows, while `events` queues review/decision changes for `conference_ai_briefing.py`; public replies are stored in `reviews` with a per-paper `paper_review_summary`
4. **Push** (`push_to_discord.py`): Canonical Publication -> Discord/Web publishers; conference detailed briefings -> compact one-line digest -> Discord; successful legacy files move to `pushed/{category}/`

### DataSource Class Hierarchy

- `DataSource` (ABC) with factory `DataSource.create(config, defaults, **ctx)`
  - `RSSDataSource` - FreshRSS SQLite DB
  - `ScrapeDataSource` - HTML scraping (GitHub Trending, DLUT sites, Chinese water journals)
  - `APIDataSource` - REST API calls (HuggingFace, DLUT recruitment, Crossref)

Conference sources are intentionally **not** routed through the `Item`/`seen-URL` contract: their unit is a submission with a stable OpenReview ID, their state is a SQLite watermark rather than a `seen` JSON, and they never enter the canonical publication store.

### Key Design Patterns

- **Idempotent**: `run` skips sources with today's briefing; `push` won't re-send archived files
- **Configuration-driven**: All sources in `config/sources.json`; adding RSS/scrape/API sources requires no code changes (custom parsers need code)
- **Flat module imports**: Scripts use `from paths import ...`; `sys.path` manipulated at import time (see `cli.py` and `conftest.py`)
- **AI fallback**: 3 retries with exponential backoff (2s/5s/10s), then switches to fallback model for 2 more attempts
- **Batch splitting**: `max_articles_per_batch=10` (default); incomplete AI responses trigger recursive halving
- **Tolerant feed matching**: `resolve_feed_id` tries exact URL -> strip query params -> strip scheme+trailing slash
- **Log redaction**: `logsafe.py` is the single place deciding what a log line may contain — a provider's 401 body can echo a masked key tail, and `requests`' `InvalidHeader` embeds the whole header value. Four scripts share it; never format an exception into a log line by hand.

## Source Configuration

Sources in `config/sources.json` have types: `rss`, `api`, `scrape`. Categories: `papers`, `ai_news`, `code`, `resource`, `conference`.

Defaults (all overridable per-source): `lookback_hours: 24`, `max_articles_per_batch: 10`, `model: deepseek-flash`, `max_content_chars: 12000` (plain-text cap for `use_content` sources; `>= 200`, truncation marker appended).

RSS sources are auto-subscribed: the first pipeline run for a category inserts any missing FreshRSS subscription (`scripts/freshrss_admin.py`, exact-URL matching — never query-stripped), so adding an RSS source to `config/sources.json` is the whole of the setup (the first briefing still waits for one FreshRSS refresh cycle, i.e. the container's cron). An optional `freshrss_category` names the FreshRSS category for the new subscription (default: Uncategorized).

Prompt templates under `prompt_templates` key use placeholders: `{count}`, `{display_name}`, `{article_list}`, `{items}`, `{date}`, `{content}`.

API sources can specify a `parser` key (e.g. `"parser": "crossref"`) to select a custom response parser.

Scrape sources with custom parsing need matching `if self.name == "..."` dispatch in `ScrapeDataSource.fetch()`.

## Environment Variables

Required: `DEEPSEEK_API_KEY`, `DISCORD_BOT_TOKEN`; `OPENREVIEW_EMAIL` + `OPENREVIEW_PASSWORD` for pipeline 6 (the API rejects anonymous note queries with a browser challenge). OpenReview authenticates by **email**, not display name; the legacy `OPENREVIEW_USERNAME` key is still read as a fallback.
Optional: `GLM_API_KEY` (Zhipu fallback model), `DISCORD_CHANNEL_PAPERS/AI_NEWS/CODE/RESOURCE`, `DISCORD_CHANNEL_CONFERENCE` (falls back to `DISCORD_CHANNEL_AI_NEWS`), `FRESHRSS_USER/PASSWORD`, `DAILYINFO_DATA_ROOT` (default: `~/.myagentdata/dailyinfo`), `DAILYINFO_FALLBACK_MODEL`, `DAILYINFO_ENV_FILE` (**test-only** — redirects every `.env` lookup; set only by `tests/conftest.py`).

Compose reads the project `.env` directly for interpolation; there are no separate `producer.env` / `push.env` files. Compose-only FreshRSS settings: `FRESHRSS_IMAGE` (default `freshrss/freshrss:1.30.4`), `FRESHRSS_BIND_ADDRESS` (default `127.0.0.1`), `FRESHRSS_PORT` (default `8081`), `FRESHRSS_CRON_MIN` (default `*/15`), and the first-install `FRESHRSS_LANGUAGE` / `FRESHRSS_BASE_URL`. Do **not** set `FRESHRSS_USER` on the `freshrss` service: the image entrypoint passes it to `create-user.php` as CLI options; only scheduler/collector consume it as a username.

Zotero 相关环境变量(`ZOTERO_API_KEY`、`ZOTERO_LIBRARY_ID`、`GDRIVE_PAPERS_PATH`)已随 zotero_sync 迁移至 mylibrary,本仓库不再需要。

## Releases

The version lives in exactly two files: `pyproject.toml` and the `dailyinfo` entry of `uv.lock`. `CHANGELOG.md` carries the notes; `.github/workflows/release.yml` carries the mechanics.

To release:

1. Add a `## [X.Y.Z] - YYYY-MM-DD` section to `CHANGELOG.md` and leave `[Unreleased]` at the top, empty.
2. Bump `pyproject.toml`, then run `uv lock` so the `dailyinfo` entry follows.
3. Commit as `chore: release vX.Y.Z`.
4. `git tag -a vX.Y.Z -m "…"` then `git push origin main --follow-tags`.

The tag push runs the whole `tests.yml` suite as a job of the release workflow (`tests.yml` filters on branches, so a tag does not also run it twice), asserts `vX.Y.Z == pyproject.toml` version, asserts the CHANGELOG section is non-empty, builds the sdist and wheel with `uv build`, and publishes a GitHub Release whose body is that section plus a `compare/previous...tag` link. A version mismatch or a missing section fails the run instead of publishing empty notes. Re-pushing a tag is safe: assets are re-uploaded with `--clobber` and the notes are rewritten.

When bumping locally, run `uv pip install -e . --reinstall` so `dailyinfo --version` matches, and delete `dailyinfo.egg-info/` in the repository root. The reinstall writes the venv's `dist-info` but does not refresh that directory; because the working directory is on `sys.path`, the leftover `dailyinfo.egg-info/` shadows the installed metadata, and `tests/test_cli.py::test_version_flag_prints_project_version` then compares against the previous version (measured on the 0.3.2 bump: the suite was red until the directory was removed).

## Testing Conventions

- **Autouse `tmp_data_root`** in `conftest.py` redirects all filesystem writes to `tmp_path` and sets `DISCORD_BOT_TOKEN`
- Modules caching paths at import time (`paths`, `datasource`, `run_pipelines`, `push_to_discord`, `cli`) must be reloaded when `DAILYINFO_DATA_ROOT` changes
- `fake_requests` fixture replaces `requests.get`/`requests.post` with a URL-prefix router
- `fake_call_ai` fixture stubs `run_pipelines.call_ai` with deterministic response, disables `time.sleep`
- `rss_db` fixture provides in-memory SQLite with fresh/stale entry fixtures
- Test files mirror source: `test_{module}.py` for `scripts/{module}.py`

**Every fix lands with proof that its test can fail** — either a mutation
(revert the fix, show the test go red) or a measured number. "The suite is
green" is not verification: on the branch that introduced this rule, seven
review rounds each found a fix that was unverified or did not do what its
message said, and none of them were visible in a passing run.

`tests/mutation_probes.py` holds the standing mutations and runs in CI
(`.github/workflows/tests.yml`). Add a probe when you close a gap; the script
fails loudly if an anchor moves rather than skipping silently. Run it from a
clean tree — it edits files and restores them.

CI also runs the whole suite a second time against a generated decoy `.env`
(`tests/decoy_env.py`), because CI has no `.env` and therefore never noticed
that a value there could change test outcomes.

`tests/check_providers.py` exercises both halves of the model chain against the
live APIs — manual, never CI, because it spends real credentials and real money.
Run it after any change to the model configuration
(`uv run python tests/check_providers.py`). Each check asserts *which* provider
answered: the fallback's output is indistinguishable from the primary's, so a
returned string proves nothing on its own.

## Agent skills

### 已迁移至 mylibrary (⚠️ 勿在此仓库使用)

以下深度文献处理 skill 已迁往 **`D:\code\mylibrary`**(`OuyangWenyu/mylibrary`)。dailyinfo 是**纯信息情报收集器**(采集 → 简报 → Discord 推送);涉及 **Zotero/PDF 下载/深度文献分析**(读库/精读/卡片/主题/公众号/播客/B站发布)的工作全部在 mylibrary 仓库执行:

| Skill | 迁移去向 |
|-------|---------|
| `weekly-review`(文献综述/精读/主题) | `D:\code\mylibrary/skills/weekly-review/` |
| `zotero-notebooklm`(NotebookLM 简报/音频) | `D:\code\mylibrary/skills/zotero-notebooklm/` |
| `weekly-report-skill`(公众号周报) | `D:\code\mylibrary/skills/weekly-report-skill/` |
| `figure-skill-v2`(配图/封面) | `D:\code\mylibrary/skills/figure-skill-v2/` |
| `bilibili-upload`(B 站发布) | `D:\code\mylibrary/skills/bilibili-upload/` |

> 本仓库 `skills/` 下若仍有同名目录,是迁移前的历史副本,请勿使用。`ai-news-weekly-polish` **保留在本仓库**(它是 dailyinfo pipeline 的直接产物)。

### Bilibili Upload (bilibili-upload) — 已迁移

Upload podcast audio to Bilibili. **该 skill 已迁移至 `D:\code\mylibrary/skills/bilibili-upload/`**。此处仅保留 biliup cookie 约定供参考:
- cookie at `~/.bilibili/cookies.json`(约 2 年有效)
- 上传失败 code 601 = 限流,等几分钟重试

## Language

- UI, documentation, and AI prompts are primarily in Chinese
- Code comments and variable names are in English
- AI-generated briefing content is in Chinese
