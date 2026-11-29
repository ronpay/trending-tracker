# Commands

All commands run from the repository root with `uv run trending-tracker ...` (or bare `trending-tracker` with `.venv` active). Global options (`--root`, `--data-dir`, `--site-dir`, `--topics-config`) go before the subcommand.

## Setup

```bash
uv sync
echo 'OPENAI_API_KEY=sk-...' > .env
```

## Common workflows

```bash
# Inspect and validate config/topics.yaml (enforces 2..255 choices)
trending-tracker topics

# Daily catch-up: fetch last 5+ days from arXiv, classify new papers, compute trends, build site/
trending-tracker run --catch-up

# Process a single UTC day
trending-tracker run --date 2026-11-26

# Backfill a date range
trending-tracker run --start 2026-11-01 --end 2026-11-28

# Recompute trends and site without hitting arXiv or OpenAI
trending-tracker trends
trending-tracker build
```

## Individual stages

```bash
# Fetch arXiv metadata into data/cache.sqlite
trending-tracker fetch --catch-up
trending-tracker fetch --start 2026-11-01 --end 2026-11-28

# Classify papers stored in data/cache.sqlite and write data/topics/YYYY-MM-DD.json
trending-tracker classify --catch-up
trending-tracker classify --all

# Import legacy data/papers/YYYY-MM-DD.json files into data/cache.sqlite
trending-tracker import-papers
```

## Preview the site

```bash
uv run python -m http.server 8000 --directory site
```

Open <http://localhost:8000>.

## Development

```bash
uv run ruff check .
uv run pytest
```
