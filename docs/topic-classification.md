# Topic classification & momentum scoring

## Predefined taxonomy (<255 topics)

Topics are defined centrally in [`config/topics.yaml`](../config/topics.yaml). Using a fixed taxonomy of 155 curated AI research topics across 14 research areas plus 1 `other_ai_research` catch-all (156 total choices, well under the OpenAI Decisions API's 255-choice limit) gives every topic a permanent ID, clean name, area tag, and human-written summary — eliminating cross-day cluster drift and duplicate topic chains.

## OpenAI Decisions API (`gpt-6-luna`)

Each paper is classified with one `POST /v1/decisions` request using a single `choice` question:

- **Explicit prompt prefix caching:** The classification instructions, disambiguation rules, and full topic catalog are placed in the `developer` message ending with `prompt_cache_breakpoint: {mode: "explicit"}` and `prompt_cache_options: {mode: "explicit"}`. The first uncached paper writes the prefix; all subsequent papers read it at 1/10th the input token price.
- **SQLite caching & checkpointing:** Results `(topic_id, confidence, top_choices)` are cached in `data/cache.sqlite` keyed by the taxonomy's SHA-256 signature and checkpointed every 200 papers.
- **Outliers:** Papers assigned to `other_ai_research`, refused by the model, or below `min_confidence` are stored in `outlier_paper_ids` so daily paper totals remain accurate without adding a generic "Other" card to the board.

## Momentum scoring

Momentum is computed independently for the **weekly (7-day)** and **monthly (30-day)** views:

- Each view compares the current window against up to three immediately preceding windows of the same length.
- Missing/unfetched days (zero papers on disk) are masked rather than counted as zero-paper collapses, and trailing unannounced days are trimmed before scoring.
- Topics first appearing inside the current window receive a volume-only score and are labelled `new` so novelty never outranks genuine bursts.
- Active topics with history are classified as `bursting`, `rising`, `steady`, or `fading`.
