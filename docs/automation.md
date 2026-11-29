# Automation and GitHub Pages

## Daily workflow (`.github/workflows/daily.yml`)

The scheduled workflow runs once every day at **07:00 UTC** (and can be triggered manually via **Actions → Daily update → Run workflow**, optionally with `start` and `end` dates for backfills):

1. Checks out `master` and sets up `uv` + locked dependencies.
2. Restores `data/cache.sqlite` from the GitHub Actions cache.
3. Runs `uv run trending-tracker run --catch-up` using `secrets.OPENAI_API_KEY`.
   - `--catch-up` re-queries the trailing 5 days (`overlap_days`) so delayed arXiv announcements still land, and automatically bridges any longer gap back to the newest stored day.
4. Commits any updates in `data/topics/` and `data/trends/` back to `master`.
5. Uploads and deploys `site/` to GitHub Pages.

## Repository settings

- **Settings → Pages → Build and deployment → Source**: **GitHub Actions**.
- **Settings → Secrets and variables → Actions**: set `OPENAI_API_KEY`.

## Pages rebuild workflow (`.github/workflows/pages.yml`)

Pushing changes to `config/`, `data/`, or `src/` also rebuilds `site/` from the committed data (without making any API calls) and redeploys GitHub Pages.
