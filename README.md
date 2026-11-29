# trending-tracker

[![Daily update](https://github.com/ronpay/trending-tracker/actions/workflows/daily.yml/badge.svg)](https://github.com/ronpay/trending-tracker/actions/workflows/daily.yml)
[![CI](https://github.com/ronpay/trending-tracker/actions/workflows/ci.yml/badge.svg)](https://github.com/ronpay/trending-tracker/actions/workflows/ci.yml)
[![Data updated](https://img.shields.io/github/last-commit/ronpay/trending-tracker?path=data&label=data%20updated)](https://github.com/ronpay/trending-tracker/commits)

**[ronpay.github.io/trending-tracker](https://ronpay.github.io/trending-tracker/)** — a daily-updated board of which AI research topics are rising on arXiv.

Every day, newly submitted arXiv papers in `cs.CV`, `cs.AI`, `cs.LG`, `cs.CL`, and `cs.RO` are classified against a predefined catalog of **155 curated AI research topics** (plus an `other_ai_research` catch-all — 156 total choices, within the OpenAI Decisions API's 255-choice limit) using the **OpenAI Decisions API (`gpt-6-luna`)**. Each topic is scored on its 7-day and 30-day momentum against prior windows and published to GitHub Pages.

## What's on the site

- **Week and Month views.** Seven days is the primary signal; thirty days shows the wider arc. Each view is scored against up to three preceding windows of the same length.
- **Predefined, stable AI taxonomy.** 155 curated topics grouped across 14 research areas (LLMs & Reasoning, AI Agents, Multimodal & Vision-Language, Generative Media & World Models, Computer Vision & 3D Geometry, Robotics & Embodied AI, Reinforcement Learning, ML Foundations & Theory, Efficient AI & Systems, Safety & Interpretability, Graphs/Time Series/Tabular, Audio/Speech/Music, AI for Science & Healthcare, and Search/RecSys/Human-AI).
- **Momentum status & filtering.** Filter topics by momentum (`bursting`, `rising`, `new`, `fading`), research area, or search query.
- **Sparklines & recent papers.** Per-day paper volume sparklines (28 days on weekly, 90 on monthly) plus expandable lists of recent arXiv papers.

## How classification works

Each paper's title, categories, and abstract are sent in a single `choice` request to `POST /v1/decisions` (`gpt-6-luna`):

- The classification instructions and full topic catalog are sent in the `developer` message with an explicit prompt-cache breakpoint (`prompt_cache_options: {mode: "explicit"}`), so every paper after the first pays the cached-input rate (1/10th normal input price).
- Answers are cached in `data/cache.sqlite` keyed by a hash signature of the model, instructions, and topic catalog, and hydrated from committed `data/topics/*.json` files on cold cache runs — so already-classified papers are never re-billed.
- Papers classified as `other_ai_research` (or refused) are tracked as outliers so they stay counted in total daily volume without cluttering the trending board.

## Run locally

Put your OpenAI API key in `.env` (`OPENAI_API_KEY=...`; `.env` is gitignored). Environment variables already set in the shell or CI take precedence.

```bash
uv sync
uv run trending-tracker topics                     # validate config/topics.yaml (<255 choices)
uv run trending-tracker run --catch-up             # fetch, classify, score trends, build site/
uv run trending-tracker run --date 2026-11-26      # process a single UTC day
uv run python -m http.server 8000 --directory site # preview at http://localhost:8000
```

## Configure

- [`config/settings.yaml`](config/settings.yaml) — tracked arXiv categories, fetch rate limits, overlap window, and recent paper count per topic.
- [`config/topics.yaml`](config/topics.yaml) — model (`gpt-6-luna`), parallel worker count, classification instructions, and the predefined topic catalog (must stay within 2–255 choices).

## Automation & GitHub Pages

The [`daily`](.github/workflows/daily.yml) GitHub Actions workflow runs every day (`0 7 * * *` UTC) and on manual `workflow_dispatch`:

1. Restores `data/cache.sqlite` from the Actions cache.
2. Runs `uv run trending-tracker run --catch-up` with `OPENAI_API_KEY` from repository secrets.
3. Commits updated `data/topics/` and `data/trends/` back to `master`.
4. Deploys `site/` to GitHub Pages.

See [`docs/commands.md`](docs/commands.md), [`docs/data-layout.md`](docs/data-layout.md), [`docs/topic-classification.md`](docs/topic-classification.md), and [`docs/automation.md`](docs/automation.md) for details.

## Development

```bash
uv sync
uv run ruff check .
uv run pytest
```

## License

MIT
