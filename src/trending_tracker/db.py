"""SQLite cache for raw arXiv papers and OpenAI Decisions topic classifications."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .io import dated_files, read_json, utc_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    arxiv_id TEXT PRIMARY KEY,
    published_date TEXT NOT NULL,
    title TEXT NOT NULL,
    abstract TEXT NOT NULL,
    authors TEXT NOT NULL,
    categories TEXT NOT NULL,
    primary_category TEXT NOT NULL,
    published TEXT NOT NULL,
    updated TEXT NOT NULL,
    url TEXT NOT NULL,
    pdf_url TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS papers_published_date ON papers(published_date);

CREATE TABLE IF NOT EXISTS fetched_days (
    day TEXT PRIMARY KEY,
    categories TEXT NOT NULL,
    paper_count INTEGER NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS classifications (
    arxiv_id TEXT NOT NULL,
    signature TEXT NOT NULL,
    topic_id TEXT,
    confidence REAL,
    top_choices TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (arxiv_id, signature)
);
CREATE INDEX IF NOT EXISTS classifications_signature ON classifications(signature);
"""


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=30.0)
    con.row_factory = sqlite3.Row
    if str(path) != ":memory:":
        con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con


def save_papers(con: sqlite3.Connection, papers: list[dict]) -> int:
    if not papers:
        return 0
    now = utc_now()
    rows = [
        (
            p["id"],
            p["published"][:10],
            p["title"],
            p.get("abstract", ""),
            json.dumps(p.get("authors", []), ensure_ascii=False),
            json.dumps(p.get("categories", []), ensure_ascii=False),
            p.get("primary_category", ""),
            p["published"],
            p.get("updated", p["published"]),
            p.get("url", f"https://arxiv.org/abs/{p['id']}"),
            p.get("pdf_url", f"https://arxiv.org/pdf/{p['id']}"),
            now,
        )
        for p in papers
    ]
    with con:
        con.executemany(
            """
            INSERT OR REPLACE INTO papers (
                arxiv_id, published_date, title, abstract, authors, categories,
                primary_category, published, updated, url, pdf_url, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    return len(rows)


def record_fetched_day(
    con: sqlite3.Connection, day: str, categories: list[str] | tuple[str, ...], paper_count: int
) -> None:
    with con:
        con.execute(
            "INSERT OR REPLACE INTO fetched_days VALUES (?, ?, ?, ?)",
            (day, json.dumps(list(categories)), paper_count, utc_now()),
        )


def _row_to_paper(row: sqlite3.Row) -> dict:
    return {
        "id": row["arxiv_id"],
        "published_date": row["published_date"],
        "title": row["title"],
        "abstract": row["abstract"],
        "authors": json.loads(row["authors"]),
        "categories": json.loads(row["categories"]),
        "primary_category": row["primary_category"],
        "published": row["published"],
        "updated": row["updated"],
        "url": row["url"],
        "pdf_url": row["pdf_url"],
    }


def get_papers_for_day(
    con: sqlite3.Connection, day: str, categories: set[str] | None = None
) -> list[dict]:
    rows = con.execute(
        "SELECT * FROM papers WHERE published_date = ? ORDER BY arxiv_id",
        (day,),
    ).fetchall()
    papers = [_row_to_paper(row) for row in rows]
    if categories is not None:
        papers = [p for p in papers if set(p["categories"]) & categories]
    return papers


def list_stored_dates(con: sqlite3.Connection) -> list[str]:
    rows = con.execute(
        """
        SELECT day FROM fetched_days
        UNION
        SELECT DISTINCT published_date AS day FROM papers
        ORDER BY day
        """
    ).fetchall()
    return [row["day"] for row in rows]


def get_classifications(
    con: sqlite3.Connection, signature: str, arxiv_ids: list[str]
) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for index in range(0, len(arxiv_ids), 500):
        chunk = arxiv_ids[index : index + 500]
        placeholders = ",".join("?" * len(chunk))
        rows = con.execute(
            f"""
            SELECT arxiv_id, topic_id, confidence, top_choices
            FROM classifications
            WHERE signature = ? AND arxiv_id IN ({placeholders})
            """,
            (signature, *chunk),
        ).fetchall()
        for row in rows:
            out[row["arxiv_id"]] = {
                "topic_id": row["topic_id"],
                "confidence": row["confidence"],
                "top_choices": json.loads(row["top_choices"]),
            }
    return out


def set_classifications(
    con: sqlite3.Connection, signature: str, items: dict[str, dict]
) -> None:
    if not items:
        return
    now = utc_now()
    rows = [
        (
            arxiv_id,
            signature,
            entry.get("topic_id"),
            entry.get("confidence"),
            json.dumps(entry.get("top_choices", []), ensure_ascii=False),
            now,
        )
        for arxiv_id, entry in items.items()
    ]
    with con:
        con.executemany(
            """
            INSERT OR REPLACE INTO classifications (
                arxiv_id, signature, topic_id, confidence, top_choices, checked_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            rows,
        )


def hydrate_classifications_from_topic_files(
    con: sqlite3.Connection, topics_dir: Path, signature: str
) -> int:
    """Seed SQLite classifications from committed daily topic files matching `signature`.

    If GitHub Actions evicts `data/cache.sqlite`, hydrating from committed daily JSON files
    keeps re-fetched overlap days from paying OpenAI again for papers already classified.
    """
    if not topics_dir.exists():
        return 0
    recovered: dict[str, dict] = {}
    for path in dated_files(topics_dir):
        payload = read_json(path)
        if not payload or payload.get("taxonomy_signature") != signature:
            continue
        for paper_id, meta in (payload.get("papers") or {}).items():
            if "topic_id" not in meta:
                continue
            recovered[paper_id] = {
                "topic_id": meta.get("topic_id"),
                "confidence": meta.get("confidence"),
                "top_choices": [],
            }
    if not recovered:
        return 0
    existing = get_classifications(con, signature, list(recovered))
    missing = {aid: val for aid, val in recovered.items() if aid not in existing}
    if missing:
        set_classifications(con, signature, missing)
    return len(missing)
