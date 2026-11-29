from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from trending_tracker import db
from trending_tracker.cli import _dates, build_parser
from trending_tracker.config import DEFAULTS, Paths
from trending_tracker.fetch import FetchConfig, fetch_range, import_legacy_papers_dir
from trending_tracker.io import write_json

ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/2608.00001v1</id>
    <updated>2026-08-15T12:00:00Z</updated><published>2026-08-15T12:00:00Z</published>
    <title>  Vision agents   that plan </title>
    <summary>We introduce an agent for visual planning.</summary>
    <author><name>Ada Researcher</name></author>
    <arxiv:primary_category term="cs.AI"/>
    <category term="cs.AI"/><category term="cs.CV"/>
    <link title="pdf" href="https://arxiv.org/pdf/2608.00001v1"/>
  </entry>
</feed>"""


def test_fetch_stores_normalized_deduplicated_papers():
    con = db.connect(":memory:")
    calls = []

    def opener(url: str, timeout: float) -> bytes:
        calls.append((url, timeout))
        return ATOM

    counts = fetch_range(
        date(2026, 8, 15),
        date(2026, 8, 15),
        con,
        FetchConfig(("cs.AI", "cs.CV"), page_size=100, request_delay=0),
        opener=opener,
    )

    assert counts == {"2026-08-15": 1}
    stored = db.get_papers_for_day(con, "2026-08-15")
    assert stored[0]["id"] == "2608.00001"
    assert stored[0]["title"] == "Vision agents that plan"
    assert stored[0]["categories"] == ["cs.AI", "cs.CV"]
    assert "submittedDate" in calls[0][0]


def _feed(entries: str, total: int) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom"
      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
  <opensearch:totalResults>{total}</opensearch:totalResults>
  {entries}
</feed>""".encode()


def _entry(index: int) -> str:
    return f"""<entry>
    <id>http://arxiv.org/abs/2608.0{index:04d}v1</id>
    <updated>2026-08-15T12:00:00Z</updated><published>2026-08-15T12:00:00Z</published>
    <title>Paper {index}</title><summary>Abstract {index}.</summary>
    <author><name>Ada Researcher</name></author>
    <arxiv:primary_category term="cs.AI"/><category term="cs.AI"/>
  </entry>"""


def test_fetch_retries_transient_transport_errors():
    con = db.connect(":memory:")
    attempts = []

    def opener(url: str, timeout: float) -> bytes:
        attempts.append(url)
        if len(attempts) == 1:
            raise OSError("SSL: UNEXPECTED_EOF_WHILE_READING")
        return _feed(_entry(1), total=1)

    counts = fetch_range(
        date(2026, 8, 15),
        date(2026, 8, 15),
        con,
        FetchConfig(page_size=100, request_delay=0, retry_delay=0),
        opener=opener,
    )

    assert len(attempts) == 2
    assert counts == {"2026-08-15": 1}


def test_fetch_retries_empty_page_instead_of_truncating():
    con = db.connect(":memory:")
    pages = []

    def opener(url: str, timeout: float) -> bytes:
        pages.append(url)
        if len(pages) == 1:
            return _feed(_entry(1) + _entry(2), total=3)
        if len(pages) == 2:
            return _feed("", total=3)
        return _feed(_entry(3), total=3)

    counts = fetch_range(
        date(2026, 8, 15),
        date(2026, 8, 15),
        con,
        FetchConfig(page_size=2, request_delay=0, retry_delay=0),
        opener=opener,
    )

    assert counts == {"2026-08-15": 3}


def test_fetch_retries_empty_first_page():
    con = db.connect(":memory:")
    pages = []

    def opener(url: str, timeout: float) -> bytes:
        pages.append(url)
        if len(pages) == 1:
            return _feed("", total=2)
        return _feed(_entry(1) + _entry(2), total=2)

    counts = fetch_range(
        date(2026, 8, 15),
        date(2026, 8, 15),
        con,
        FetchConfig(page_size=100, request_delay=0, retry_delay=0),
        opener=opener,
    )

    assert len(pages) == 2
    assert counts == {"2026-08-15": 2}


def test_fetch_accepts_a_genuinely_empty_range():
    con = db.connect(":memory:")
    pages = []

    def opener(url: str, timeout: float) -> bytes:
        pages.append(url)
        return _feed("", total=0)

    counts = fetch_range(
        date(2026, 8, 16),
        date(2026, 8, 16),
        con,
        FetchConfig(page_size=100, request_delay=0, retry_delay=0),
        opener=opener,
    )

    assert len(pages) == 1
    assert counts == {"2026-08-16": 0}


def test_fetch_merges_idempotently():
    con = db.connect(":memory:")
    for _ in range(2):
        fetch_range(
            date(2026, 8, 15),
            date(2026, 8, 15),
            con,
            FetchConfig(page_size=100, request_delay=0),
            opener=lambda _url, _timeout: ATOM,
        )
    assert len(db.get_papers_for_day(con, "2026-08-15")) == 1


def test_import_legacy_papers_filters_to_categories(tmp_path: Path):
    papers_dir = tmp_path / "papers"
    write_json(
        papers_dir / "2026-08-15.json",
        {
            "date": "2026-08-15",
            "papers": [
                {
                    "id": "2608.00001",
                    "title": "Vision paper",
                    "abstract": "abs",
                    "categories": ["cs.CV"],
                    "primary_category": "cs.CV",
                    "published": "2026-08-15T10:00:00Z",
                },
                {
                    "id": "2608.00002",
                    "title": "HCI only paper",
                    "abstract": "abs",
                    "categories": ["cs.HC"],
                    "primary_category": "cs.HC",
                    "published": "2026-08-15T10:00:00Z",
                },
            ],
        },
    )
    con = db.connect(":memory:")
    counts = import_legacy_papers_dir(papers_dir, con, ("cs.CV", "cs.AI"))
    assert counts == {"2026-08-15": 1}
    assert [p["id"] for p in db.get_papers_for_day(con, "2026-08-15")] == ["2608.00001"]


def _catch_up_args(data_dir: Path, *options: str):
    return build_parser().parse_args(["--data-dir", str(data_dir), "fetch", "--catch-up", *options])


def _store_topic_day(data_dir: Path, day: date) -> None:
    write_json(
        data_dir / "topics" / f"{day.isoformat()}.json",
        {"date": day.isoformat(), "paper_count": 0, "topics": [], "papers": {}},
    )


def test_catch_up_reasks_overlap_window_when_current(tmp_path: Path):
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    _store_topic_day(tmp_path, yesterday)
    con = db.connect(":memory:")
    paths = Paths(tmp_path, data_dir_override=tmp_path)
    assert _dates(_catch_up_args(tmp_path), paths, con, DEFAULTS) == (
        yesterday - timedelta(days=4),
        yesterday,
    )


def test_catch_up_starts_at_newest_stored_day_after_gap(tmp_path: Path):
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    latest = yesterday - timedelta(days=20)
    _store_topic_day(tmp_path, latest)
    con = db.connect(":memory:")
    paths = Paths(tmp_path, data_dir_override=tmp_path)
    assert _dates(_catch_up_args(tmp_path), paths, con, DEFAULTS) == (latest, yesterday)


def test_catch_up_overlap_days_and_validation(tmp_path: Path):
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    _store_topic_day(tmp_path, yesterday)
    con = db.connect(":memory:")
    paths = Paths(tmp_path, data_dir_override=tmp_path)
    assert _dates(_catch_up_args(tmp_path, "--overlap-days", "1"), paths, con, DEFAULTS) == (
        yesterday,
        yesterday,
    )
    with pytest.raises(ValueError):
        _dates(_catch_up_args(tmp_path, "--overlap-days", "0"), paths, con, DEFAULTS)
    with pytest.raises(ValueError):
        _dates(_catch_up_args(tmp_path, "--start", "2026-08-01"), paths, con, DEFAULTS)
