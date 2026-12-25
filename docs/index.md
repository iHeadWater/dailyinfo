# DailyInfo

Read-only MCP access to generated or delivered briefings is an optional component. See [MCP connection and deployment](mcp.md) for Streamable HTTP and per-user Bearer authentication, and [collection-only deployment](production.md) for production without Discord publishing.

[中文](https://github.com/iHeadWater/dailyinfo/blob/main/README.zh-CN.md) | English

DailyInfo is an automated research intelligence collector for AI for Science researchers. Every day it gathers journal papers, AI news, arXiv preprints, code trends, university notices, and conference submissions from RSS feeds, scraped pages, APIs, and OpenReview — then turns them into concise Chinese-language briefings delivered to Discord and, optionally, the Web.

## How It Works

One orchestrated system, seven independent information pipelines:

```text
FreshRSS / scrape / API / OpenReview
  -> dailyinfo run
  -> canonical PublicationStore (seven categories)
     + conference SQLite + review briefings
  -> dailyinfo push / publish --sink web|discord
  -> Discord + Web + local archive
```

1. **Collect** — seven independent pipelines pull from 40+ feeds, pages, APIs, and OpenReview. A failure in one never blocks the others.
2. **Summarize and finalize** — DeepSeek produces structured Chinese summaries. The seven canonical categories (`papers`, `ai_news`, `code`, `resource`, `arxiv`, `funding`, `conference`) are validated into one canonical `PublicationBundle` per category/date. Conference statistics snapshots produce the snapshot-day `conference` briefing; conference submissions and public reviews remain in a dedicated SQLite store with deterministic listings and AI review briefings.
3. **Deliver** — `dailyinfo push` sends Discord; `dailyinfo publish --sink web` sends the canonical Web bundle. The legacy conference review digest pushes one line per paper. Delivery state is independent and retryable.

You wake up to a curated digest of everything relevant to your field — no feed readers to check, no email, no noise.

## Features

| | |
|---|---|
| **Seven pipelines** | Papers (30+ journals, including Chinese water-resources journals) · AI news · arXiv CS.AI (up to 500 preprints/day) · GitHub trending + HuggingFace models · University notices · Conference submissions (ICLR 2027, ICML 2027, NeurIPS 2026) · Government funding notices (deadlines tracked until expiry) |
| **Review-aware conference digest** | OpenReview submissions, public reviews, decisions, rebuttals, and rating signals; Discord gets one line per paper, detailed briefings stay local |
| **Conference statistics snapshots** | Institution and field statistics from the venue program feed, with curated institution aliases, unmapped affiliations kept separate, snapshot-day canonical briefings, CSV/JSON exports, and six read-only MCP tools |
| **Chinese-first briefings** | AI summaries in Chinese with automatic fallback to a Zhipu GLM model when the primary API fails |
| **Configuration-driven** | Sources live in `config/packs/*.json`; enable a pack (and discipline filter) in your data-root `subscription.json` — no code changes required. See `config/packs/README.md` |
| **Idempotent & safe to rerun** | Sources with today's briefing are skipped; pushed files are never re-sent |
| **Resilient** | Retries with exponential backoff, batch splitting on partial AI responses, per-source isolation |
| **Self-hosted scheduler** | The compose stack runs daily collection, generation and Discord push on its own; Web publishing runs as a host-side dailyinfo launchd task (Node/git live on the host). External cron or agent runtimes remain optional |

## Screenshots

Put screenshots in `pictures/` with these names and they will render here.

### Discord Briefings

#### University Updates

![Discord university updates briefing](pictures/discord-university-updates.png)

#### Journal Papers

![Discord journal papers briefing](pictures/discord-journal-papers.png)

#### arXiv Papers

![Discord arXiv papers briefing](pictures/discord-arxiv-papers.png)

#### AI News

![Discord AI news briefing](pictures/discord-ai-news.png)

#### Code Trending

![Discord code trending briefing](pictures/discord-code-trending.png)

## Data Layout

Default data root: `~/.myagentdata/dailyinfo/`. Override it with `DAILYINFO_DATA_ROOT`.

```text
~/.myagentdata/dailyinfo/
├── freshrss/data/       # FreshRSS SQLite + config
├── conference/          # OpenReview SQLite + archive_* statistics snapshots (schema v4)
│   └── stats/           # Per-snapshot CSV/JSON exports + archive-only MCP mirror
├── briefings/           # Files waiting to be pushed
│   ├── papers/
│   ├── ai_news/
│   ├── arxiv/
│   ├── code/
│   ├── resource/
│   ├── conference/      # deterministic listing + detailed AI review briefings
│   └── funding/         # funding notice Markdown
├── pushed/              # Successfully pushed archive
│   ├── papers/
│   ├── ai_news/
│   ├── arxiv/
│   ├── code/
│   ├── resource/
│   └── conference/
├── publications/         # Canonical Publication v1 store
├── deliveries/           # Independent Discord/Web delivery state
└── state/                # Runtime markers and scheduler state
```

## Quick Start

```bash
git clone <repo-url>
cd dailyinfo

cp .env.example .env
# Fill DEEPSEEK_API_KEY, DISCORD_BOT_TOKEN, and OpenReview credentials for pipeline 6.

uv sync --python python3
uv pip install -e .
dailyinfo install

# Local development: FreshRSS container + manual run/push
dailyinfo start
dailyinfo run
dailyinfo push

# Production: self-hosted scheduler + read-only MCP
docker compose up -d

# macOS: host-side Web publishing at 07:40 (requires Node 22/npm/git)
./deploy/launchd/install-web-publish.sh
```

`dailyinfo install` validates `.env`, creates local data directories, and installs dependencies. It never writes host crontab entries: the compose stack owns the daily `run`/`push` jobs, while Web publishing is a separate host task. External cron/agent runtimes remain optional. See [Production Deployment](production.md).

## Main Commands

| Command | Purpose |
|---------|---------|
| `dailyinfo install` | Validate environment and create data directories |
| `dailyinfo start` / `stop` / `restart` | Manage the development FreshRSS container |
| `dailyinfo run` | Run all seven pipelines |
| `dailyinfo run -p 1` | Pipeline 1: journal papers |
| `dailyinfo run -p 2` | Pipeline 2: AI news |
| `dailyinfo run -p 3` | Pipeline 3: arXiv CS.AI |
| `dailyinfo run -p 4` | Pipeline 4: code trending |
| `dailyinfo run -p 5` | Pipeline 5: university notices |
| `dailyinfo run -p 6` | Pipeline 6: OpenReview conference submissions and enabled conference statistics |
| `dailyinfo run -p 6 --source openreview_iclr_2027` | One conference source |
| `dailyinfo run -p 7` | Pipeline 7: government funding notices (no Discord sink) |
| `dailyinfo conference-stats` | Build conference institution/field statistics snapshots and the canonical `conference` briefing |
| `dailyinfo conference-stats --source openreview_neurips_2026` | One statistics-enabled conference source |
| `dailyinfo conference-stats --snapshot-date 2026-12-15` | Backfill or select a snapshot date |
| `dailyinfo conference-stats --force` | Rebuild and re-render the same day |
| `dailyinfo run -f all` | Force regeneration for all sources |
| `dailyinfo push` | Push pending briefings to Discord and archive them |
| `dailyinfo push -c conference` | Push only the conference review digest |
| `dailyinfo push -d 2026-04-22` | Push briefings for a specific date |
| `dailyinfo publish --sink web` | Publish canonical briefings to the configured `dailyinfo-web` checkout |
| `dailyinfo publish --sink discord` | Deliver canonical briefings to Discord |
| `dailyinfo publish --sink all` | Attempt Discord and Web independently |
| `dailyinfo publish --sink web --force` | Reconcile Web even when delivery state is already successful |
| `dailyinfo push -c weekly` | Push the weekly recap only |
| `dailyinfo weekly` | Generate a weekly AI news recap from recent briefings |
| `dailyinfo status` | Show today's briefing/archive counts |
| `dailyinfo logs` | Tail the execution log |
| `dailyinfo cache-clear` | Clear a source's FreshRSS cache (default `arxiv_cs_ai`) |
| `dailyinfo clean-cache` | Delete FreshRSS cache files older than N hours (default 24h) |

Scheduler operations inside the production stack:

```bash
docker compose exec scheduler python -m scripts.scheduler status
docker compose exec scheduler python -m scripts.scheduler healthcheck
```

## Environment Variables

| Variable | Purpose |
|----------|---------|
| `DEEPSEEK_API_KEY` | DeepSeek API key (primary model for `dailyinfo run`) |
| `DISCORD_BOT_TOKEN` | Discord bot token for `dailyinfo push` |
| `DISCORD_CHANNEL_PAPERS` / `_AI_NEWS` / `_ARXIV` / `_CODE` / `_RESOURCE` / `_CONFERENCE` | Optional category channel IDs; conference falls back to `_AI_NEWS` |
| `OPENREVIEW_EMAIL` / `OPENREVIEW_PASSWORD` | OpenReview credentials for pipeline 6 (email, not display name) |
| `FRESHRSS_USER` | FreshRSS username (also used by the compose stack) |
| `FRESHRSS_PASSWORD` | FreshRSS initial password |
| `FRESHRSS_BIND_ADDRESS` / `FRESHRSS_PORT` | Production FreshRSS Web UI bind address/port (default `127.0.0.1:8081`) |
| `FRESHRSS_IMAGE` | FreshRSS image (default `freshrss/freshrss:1.30.4`) |
| `FRESHRSS_CRON_MIN` | In-container RSS refresh interval (default `7,22,37,52`, staggered off `:00`); FreshRSS `limits.cache_duration_max` is kept at `3600` |
| `FRESHRSS_LANGUAGE` / `FRESHRSS_BASE_URL` | FreshRSS install language/base URL for a new data directory |
| `DAILYINFO_DATA_ROOT` | Override default data root |
| `DAILYINFO_WEB_REPO` | Required local `dailyinfo-web` checkout for Web publishing |
| `DAILYINFO_WEB_REMOTE` | Expected Web `origin` URL (default official repository) |
| `DAILYINFO_WEB_BRANCH` | Expected Web branch (default `main`) |
| `GLM_API_KEY` | Zhipu GLM API key (optional, used for fallback model) |
| `DAILYINFO_ENV` | Environment: `prod` / `dev` / `staging` (default `prod`) |
| `DAILYINFO_FALLBACK_MODEL` | Fallback model when DeepSeek returns empty (default `glm-5.3-flash`, a Zhipu model name) |

## Scheduling and Agents

Production scheduling is owned by dailyinfo: the `scheduler` container reads `deploy/crontab.*` through supercronic, records job outcomes, catches up missed jobs, and exposes a healthcheck. Web publishing is a host-side dailyinfo launchd task at 07:40 because it needs Node 22/npm and git push credentials. `dailyinfo install` never writes host crontab entries.

| Responsibility | Owner |
|----------------|-------|
| FreshRSS container and local data layout | DailyInfo |
| `dailyinfo run` / `push` / `publish` | DailyInfo |
| Timed `run` / `push` | dailyinfo `scheduler` container (default); external cron, myopenclaw, or agent runtime optional |
| Timed Web publish | dailyinfo host launchd task (macOS default); systemd timer/cron on Linux |

> Pipeline 6 (conference) is scheduled at 05:00 in `deploy/crontab.*` (`run-job conference`) and runs OpenReview conference submissions plus enabled conference statistics; the canonical `conference` briefing has no Discord sink and is published by the normal web-publish task. The legacy conference review digest (`dailyinfo push -c conference`) remains manual/external-cron only. Pipeline 7 (funding) is scheduled at 04:45 and also has no Discord sink.

## Documentation

- [Architecture](architecture.md)
- [Publication Architecture](publication-architecture.md)
- [CLI Reference](cli.md)
- [Agent Config](agent-config.md)
- [Information Sources](sources.md)
- [Read-only MCP](mcp.md)
- [Production Deployment](production.md)

## License

BSD 3-Clause License. See [LICENSE](https://github.com/iHeadWater/dailyinfo/blob/main/LICENSE) for details.
