import json
import math
from datetime import date, timedelta
from pathlib import Path

from trending_tracker import db
from trending_tracker.classify import parse_topics
from trending_tracker.io import write_json
from trending_tracker.site import build_site
from trending_tracker.trends import calculate_trends

CFG = parse_topics(
    {
        "model": "gpt-6-luna",
        "other_topic_id": "other_ai_research",
        "question": "Pick one topic.",
        "instructions": "Classify AI papers.",
        "topics": [
            {
                "id": "language_agents",
                "name": "Language agents",
                "area": "AI Agents",
                "summary": "Autonomous agents using tools and planning.",
                "scope": "LLM agents, tool use.",
            },
            {
                "id": "quantum_ml",
                "name": "Quantum error correction",
                "area": "Efficient AI",
                "summary": "AI decoders for quantum circuits.",
                "scope": "Quantum error correction.",
            },
            {
                "id": "other_ai_research",
                "name": "Other",
                "area": "Other",
                "summary": "Fallback.",
                "scope": "Fallback.",
            },
        ],
    }
)


def _day(
    day: str,
    topic_counts: dict[str, int],
    *,
    paper_count: int | None = None,
    taxonomy_signature: str = "",
) -> dict:
    topics = []
    papers = {}
    for topic_id, count in topic_counts.items():
        ids = [f"{day}.{topic_id}.{index}" for index in range(count)]
        topics.append({"topic_id": topic_id, "count": count, "paper_ids": ids})
        for pid in ids:
            papers[pid] = {
                "title": f"Paper {pid}",
                "url": f"https://arxiv.org/abs/{pid}",
                "primary_category": "cs.AI",
                "topic_id": topic_id,
                "confidence": 0.9,
            }
    return {
        "date": day,
        "taxonomy_signature": taxonomy_signature or CFG.signature,
        "paper_count": paper_count if paper_count is not None else len(papers),
        "classified_count": len(papers),
        "outlier_count": 0,
        "outlier_paper_ids": [],
        "topics": topics,
        "papers": papers,
    }


def _days(start: str, length: int) -> list[str]:
    first = date.fromisoformat(start)
    return [(first + timedelta(days=offset)).isoformat() for offset in range(length)]


def test_trends_and_site_pipeline(tmp_path: Path):
    data_dir = tmp_path / "data"
    days = ["2026-08-13", "2026-08-14", "2026-08-15"]
    counts = [2, 3, 7]
    for day, count in zip(days, counts, strict=True):
        write_json(data_dir / "topics" / f"{day}.json", _day(day, {"language_agents": count}))

    trends = calculate_trends(data_dir, CFG, recent_papers_per_topic=10)
    topic = trends["topics"][0]
    assert topic["topic_id"] == "language_agents"
    assert topic["name"] == "Language agents"
    assert topic["area"] == "AI Agents"
    assert topic["counts"] == counts
    assert topic["periods"]["weekly"]["count"] == sum(counts)
    assert topic["periods"]["weekly"]["status"] == "new"
    assert len(topic["latest_paper_ids"]) == 10

    site_dir = tmp_path / "site"
    result = build_site(data_dir, site_dir)
    assert result == {"output": str(site_dir), "paper_count": 10, "topic_count": 1}
    assert (site_dir / "weekly" / "index.html").exists()
    assert (site_dir / "monthly" / "index.html").exists()
    assert not (site_dir / "daily").exists()
    assert 'data-view="weekly"' in (site_dir / "index.html").read_text()

    dashboard = json.loads((site_dir / "data" / "dashboard.json").read_text())
    assert dashboard["topics"][0]["name"] == "Language agents"
    assert dashboard["topics"][0]["area"] == "AI Agents"
    linked = set(dashboard["topics"][0]["latest_paper_ids"])
    assert set(dashboard["papers"]) == linked
    assert all(set(paper) == {"title", "url"} for paper in dashboard["papers"].values())
    assert dashboard["paper_days"] == {"2026-08-13": 2, "2026-08-14": 3, "2026-08-15": 7}


def test_new_topic_is_labelled_new_not_bursting(tmp_path: Path):
    data_dir = tmp_path / "data"
    days = _days("2026-07-26", 21)
    for day in days:
        counts = {"language_agents": 2}
        if day == days[-1]:
            counts["quantum_ml"] = 30
        write_json(data_dir / "topics" / f"{day}.json", _day(day, counts))

    trends = calculate_trends(data_dir, CFG)
    by_id = {topic["topic_id"]: topic for topic in trends["topics"]}
    newcomer = by_id["quantum_ml"]["periods"]["weekly"]
    assert newcomer["status"] == "new"
    assert newcomer["score"] == round(math.log1p(30), 3)
    assert by_id["language_agents"]["periods"]["weekly"]["status"] != "new"


def test_trailing_empty_days_do_not_zero_out_momentum(tmp_path: Path):
    data_dir = tmp_path / "data"
    for day, count in zip(["2026-08-13", "2026-08-14"], [3, 9], strict=True):
        write_json(data_dir / "topics" / f"{day}.json", _day(day, {"language_agents": count}))
    write_json(data_dir / "topics" / "2026-08-15.json", _day("2026-08-15", {}, paper_count=0))

    trends = calculate_trends(data_dir, CFG)
    assert trends["dates"][-1] == "2026-08-14"
    topic = trends["topics"][0]
    assert topic["periods"]["weekly"]["count"] == 12
    assert topic["periods"]["weekly"]["status"] != "fading"
    assert topic["periods"]["weekly"]["score"] > 0


def test_empty_trends_are_written(tmp_path: Path):
    result = calculate_trends(tmp_path / "data", CFG)
    assert result["dates"] == []
    assert (tmp_path / "data" / "trends" / "trends.json").exists()


def test_unfetched_day_does_not_read_as_fading(tmp_path: Path):
    data_dir = tmp_path / "data"
    days = _days("2026-07-26", 21)
    gap = days[-3]
    for day in days:
        if day == gap:
            write_json(data_dir / "topics" / f"{day}.json", _day(day, {}, paper_count=0))
            continue
        write_json(
            data_dir / "topics" / f"{day}.json",
            _day(day, {"language_agents": 2}, paper_count=40),
        )

    trends = calculate_trends(data_dir, CFG)
    weekly = trends["topics"][0]["periods"]["weekly"]
    assert weekly["count"] == 12
    assert weekly["baseline"] == 14.0
    assert weekly["change"] == 0.0
    assert weekly["status"] == "steady"


def test_sparse_day_is_detected(tmp_path: Path):
    data_dir = tmp_path / "data"
    weekly_shape = [200, 500, 500, 450, 450, 350, 200]
    days = _days("2026-07-26", 21)
    thin = days[-2]
    for ordinal, day in enumerate(days, 1):
        papers = weekly_shape[ordinal % 7 - 1]
        write_json(
            data_dir / "topics" / f"{day}.json",
            _day(day, {"language_agents": 2}, paper_count=30 if day == thin else papers),
        )

    trends = calculate_trends(data_dir, CFG)
    assert [entry["date"] for entry in trends["sparse_days"]] == [thin]
    assert trends["sparse_days"][0]["papers"] == 30
    assert trends["sparse_days"][0]["expected"] == 350


def test_hydrate_classifications_recovers_from_committed_topic_files(tmp_path: Path):
    topics_dir = tmp_path / "topics"
    write_json(topics_dir / "2026-08-15.json", _day("2026-08-15", {"language_agents": 3}))

    con = db.connect(":memory:")
    recovered = db.hydrate_classifications_from_topic_files(con, topics_dir, CFG.signature)
    assert recovered == 3
    cached = db.get_classifications(con, CFG.signature, ["2026-08-15.language_agents.0"])
    assert cached["2026-08-15.language_agents.0"]["topic_id"] == "language_agents"
