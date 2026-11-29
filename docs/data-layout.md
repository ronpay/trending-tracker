# Data layout

```text
config/
├── settings.yaml             # arXiv categories, fetch rate limits, trend options
└── topics.yaml               # predefined AI topic taxonomy (<255 choices) & guidelines

data/
├── cache.sqlite              # gitignored SQLite cache: raw arXiv papers + Decisions answers
├── topics/YYYY-MM-DD.json    # committed compact daily topic counts & paper index (no abstracts)
└── trends/trends.json        # committed weekly/monthly time series & momentum scores

site/                         # gitignored static build deployed to GitHub Pages
├── index.html
├── weekly/index.html
├── monthly/index.html
├── data/dashboard.json
└── assets/
```

## Why raw abstracts live in SQLite instead of git

Storing full arXiv abstracts in git grows by hundreds of megabytes per year. Keeping raw paper metadata and OpenAI Decisions answers in `data/cache.sqlite` (persisted across GitHub Actions runs via `actions/cache`) keeps the repository small while preserving every day's classified topic counts and `{title, url, topic_id, confidence}` paper index in `data/topics/YYYY-MM-DD.json`.

If the Actions cache is ever evicted, `classify` automatically hydrates already-classified paper IDs from committed `data/topics/YYYY-MM-DD.json` files whose `taxonomy_signature` matches `config/topics.yaml`, preventing duplicate OpenAI charges.
