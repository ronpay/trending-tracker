"""Fetch arXiv paper metadata into the local SQLite cache."""

from __future__ import annotations

import re
import sqlite3
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as datetime_time
from pathlib import Path

import httpx

from . import db
from .config import DEFAULT_CATEGORIES
from .io import date_range, dated_files, read_json

ARXIV_API = "https://export.arxiv.org/api/query"
ATOM = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
    "opensearch": "http://a9.com/-/spec/opensearch/1.1/",
}
USER_AGENT = "trending-tracker/0.2 (+https://github.com/ronpay/trending-tracker)"


@dataclass(frozen=True)
class FetchConfig:
    categories: tuple[str, ...] = DEFAULT_CATEGORIES
    page_size: int = 200
    request_delay: float = 3.0
    timeout: float = 45.0
    max_results: int | None = None
    max_attempts: int = 4
    retry_delay: float = 5.0
    chunk_days: int = 7


def fetch_range(
    start: date,
    end: date,
    con: sqlite3.Connection,
    config: FetchConfig,
    *,
    opener: Callable[[str, float], bytes] | None = None,
    log: Callable[[str], None] = lambda _: None,
) -> dict[str, int]:
    """Fetch a UTC date interval in bounded chunks and upsert papers into SQLite."""
    counts: dict[str, int] = {}
    cat_set = set(config.categories)
    chunk_days = max(1, config.chunk_days)

    http_client: httpx.Client | None = None
    if opener is None:
        http_client = httpx.Client(
            timeout=config.timeout,
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
        )

        def default_opener(url: str, timeout: float) -> bytes:
            response = http_client.get(url, timeout=timeout)
            response.raise_for_status()
            return response.content

        active_opener = default_opener
    else:
        active_opener = opener

    try:
        chunk_start = start
        first_chunk = True
        while chunk_start <= end:
            chunk_end = min(end, chunk_start + timedelta(days=chunk_days - 1))
            if not first_chunk and config.request_delay:
                time.sleep(config.request_delay)
            first_chunk = False
            if chunk_end != chunk_start:
                log(f"fetch: querying arXiv {chunk_start} .. {chunk_end}")
            papers = fetch_arxiv(chunk_start, chunk_end, config, opener=active_opener)
            db.save_papers(con, papers)
            for target_date in date_range(chunk_start, chunk_end):
                day = target_date.isoformat()
                day_count = len(db.get_papers_for_day(con, day, cat_set))
                db.record_fetched_day(con, day, config.categories, day_count)
                counts[day] = day_count
            chunk_start = chunk_end + timedelta(days=1)
    finally:
        if http_client is not None:
            http_client.close()
    return counts


def fetch_arxiv(
    start: date,
    end: date,
    config: FetchConfig,
    *,
    opener: Callable[[str, float], bytes],
) -> list[dict]:
    start_at = datetime.combine(start, datetime_time.min, tzinfo=UTC)
    end_at = datetime.combine(end + timedelta(days=1), datetime_time.min, tzinfo=UTC)
    date_clause = f"submittedDate:[{start_at:%Y%m%d%H%M} TO {end_at:%Y%m%d%H%M}]"
    category_clause = " OR ".join(f"cat:{category}" for category in config.categories)
    query = f"({category_clause}) AND {date_clause}"

    papers: dict[str, dict] = {}
    offset = 0
    total_results: int | None = None
    while True:
        remaining = None if config.max_results is None else config.max_results - len(papers)
        if remaining is not None and remaining <= 0:
            break
        page_size = config.page_size if remaining is None else min(config.page_size, remaining)
        parameters = urllib.parse.urlencode(
            {
                "search_query": query,
                "start": offset,
                "max_results": page_size,
                "sortBy": "submittedDate",
                "sortOrder": "ascending",
            }
        )
        url = f"{ARXIV_API}?{parameters}"
        expect_entries = total_results is not None and offset < total_results
        root = _request_page(url, config, opener, expect_entries)
        if total_results is None:
            total_results = _total_results(root)
            if total_results and offset < total_results and not root.findall("atom:entry", ATOM):
                root = _request_page(url, config, opener, True)
        entries = root.findall("atom:entry", ATOM)
        for entry in entries:
            paper = _parse_entry(entry)
            published_date = date.fromisoformat(paper["published"][:10])
            if start <= published_date <= end:
                papers[paper["id"]] = paper
        offset += len(entries)
        if not entries:
            break
        if total_results is not None:
            if offset >= total_results:
                break
        elif len(entries) < page_size:
            break
        if config.request_delay:
            time.sleep(config.request_delay)
    return sorted(papers.values(), key=lambda paper: paper["id"])


def import_legacy_papers_dir(
    papers_dir: Path,
    con: sqlite3.Connection,
    categories: list[str] | tuple[str, ...],
) -> dict[str, int]:
    """Import historical `data/papers/YYYY-MM-DD.json` files filtered to `categories`."""
    cat_set = set(categories)
    counts: dict[str, int] = {}
    if not papers_dir.exists():
        return counts
    for path in dated_files(papers_dir):
        payload = read_json(path)
        if not payload:
            continue
        day = payload.get("date") or path.stem
        filtered = [
            paper
            for paper in payload.get("papers", [])
            if set(paper.get("categories", [])) & cat_set
        ]
        if filtered:
            db.save_papers(con, filtered)
        db.record_fetched_day(con, day, categories, len(filtered))
        counts[day] = len(filtered)
    return counts


def _request_page(
    url: str,
    config: FetchConfig,
    opener: Callable[[str, float], bytes],
    expect_entries: bool,
) -> ET.Element:
    """Fetch one Atom page, retrying transport/HTTP errors and unexpectedly empty pages."""
    last_error: Exception | None = None
    attempts = max(1, config.max_attempts)
    for attempt in range(1, attempts + 1):
        try:
            root = ET.fromstring(opener(url, config.timeout))
        except (OSError, httpx.HTTPError, ET.ParseError) as exc:
            last_error = exc
        else:
            if root.findall("atom:entry", ATOM) or not expect_entries:
                return root
            last_error = RuntimeError("arXiv returned an empty page mid-result-set")
        if attempt < attempts:
            time.sleep(config.retry_delay * attempt)
    raise RuntimeError(f"arXiv request failed after {config.max_attempts} attempts: {last_error}")


def _total_results(root: ET.Element) -> int | None:
    node = root.find("opensearch:totalResults", ATOM)
    if node is None or not node.text:
        return None
    try:
        return int(node.text)
    except ValueError:
        return None


def _parse_entry(entry: ET.Element) -> dict:
    raw_id = _text(entry, "atom:id")
    match = re.search(r"/abs/([^/?#]+)", raw_id)
    arxiv_id = (match.group(1) if match else raw_id.rsplit("/", 1)[-1]).split("v", 1)[0]
    categories = sorted({node.attrib["term"] for node in entry.findall("atom:category", ATOM)})
    authors = [
        _clean_text(_text(author, "atom:name")) for author in entry.findall("atom:author", ATOM)
    ]
    pdf_url = next(
        (
            link.attrib.get("href", "")
            for link in entry.findall("atom:link", ATOM)
            if link.attrib.get("title") == "pdf"
        ),
        f"https://arxiv.org/pdf/{arxiv_id}",
    )
    return {
        "id": arxiv_id,
        "title": _clean_text(_text(entry, "atom:title")),
        "abstract": _clean_text(_text(entry, "atom:summary")),
        "authors": authors,
        "categories": categories,
        "primary_category": _primary_category(entry, categories),
        "published": _text(entry, "atom:published"),
        "updated": _text(entry, "atom:updated"),
        "url": f"https://arxiv.org/abs/{arxiv_id}",
        "pdf_url": pdf_url,
    }


def _text(node: ET.Element, path: str) -> str:
    found = node.find(path, ATOM)
    return found.text.strip() if found is not None and found.text else ""


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _primary_category(entry: ET.Element, fallback: list[str]) -> str:
    node = entry.find("arxiv:primary_category", ATOM)
    return node.attrib.get("term", "") if node is not None else (fallback[0] if fallback else "")
