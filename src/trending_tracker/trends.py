"""Calculate weekly and monthly volume and momentum trends across predefined topics."""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import date
from pathlib import Path

from .classify import TopicConfig
from .io import date_range, dated_files, read_json, utc_now, write_json

# Each view is scored on its own window: the current window against up to three prior
# windows of the same length. Seven days is the shortest published window because arXiv's
# announcement cycle swings sharply across weekdays; a week contains every weekday once.
PERIODS = {"weekly": 7, "monthly": 30}


def calculate_trends(
    data_dir: Path,
    cfg: TopicConfig,
    *,
    recent_papers_per_topic: int = 12,
) -> dict:
    topic_files = dated_files(data_dir / "topics")
    meta_by_id = cfg.by_id
    excluded_id = cfg.other_topic_id

    daily_counts: defaultdict[str, defaultdict[str, int]] = defaultdict(lambda: defaultdict(int))
    daily_papers: defaultdict[str, dict[str, list[str]]] = defaultdict(dict)
    available_dates: list[date] = []
    papers_by_date: dict[str, int] = {}
    classified_by_date: dict[str, int] = {}
    outliers_by_date: dict[str, int] = {}

    for path in topic_files:
        payload = read_json(path)
        if not payload:
            continue
        day = payload["date"]
        available_dates.append(date.fromisoformat(day))
        topics_list = payload.get("topics", [])
        outliers = payload.get("outlier_count", 0)
        papers_by_date[day] = payload.get(
            "paper_count",
            sum(topic.get("count", 0) for topic in topics_list) + outliers,
        )
        classified_by_date[day] = payload.get("classified_count", papers_by_date[day])
        outliers_by_date[day] = outliers

        for topic in topics_list:
            topic_id = topic.get("topic_id")
            if not topic_id or topic_id == excluded_id:
                continue
            daily_counts[topic_id][day] += int(topic.get("count", 0))
            paper_ids = list(topic.get("paper_ids", []))
            if paper_ids:
                daily_papers[topic_id].setdefault(day, []).extend(paper_ids)

    if not available_dates:
        result = {
            "generated_at": utc_now(),
            "model": cfg.model,
            "taxonomy_signature": cfg.signature,
            "taxonomy_size": len(cfg.board_topics),
            "areas": _ordered_areas(cfg),
            "dates": [],
            "topics": [],
            "sparse_days": [],
        }
        write_json(data_dir / "trends" / "trends.json", result)
        return result

    dates = [value.isoformat() for value in date_range(min(available_dates), max(available_dates))]
    # Anchor momentum to the newest day that actually carries papers; arXiv announces on a
    # delay, so the latest calendar day may still be empty.
    while len(dates) > 1 and papers_by_date.get(dates[-1], 0) == 0:
        dates.pop()

    # A day with zero papers on disk is treated as a missing day rather than a quiet zero day.
    covered = [papers_by_date.get(day, 0) > 0 for day in dates]

    topics = []
    for topic_id, counts_by_date in daily_counts.items():
        counts = [counts_by_date.get(day, 0) for day in dates]
        paper_total = sum(counts)
        if paper_total <= 0:
            continue
        first_index = next((index for index, count in enumerate(counts) if count), len(counts) - 1)
        latest_active = next(
            (day for day, count in zip(reversed(dates), reversed(counts), strict=True) if count),
            dates[-1],
        )
        latest_paper_ids = _recent_paper_ids(
            dates, daily_papers[topic_id], limit=recent_papers_per_topic
        )
        meta = meta_by_id.get(topic_id)
        topics.append(
            {
                "topic_id": topic_id,
                "name": meta.name if meta else topic_id,
                "area": meta.area if meta else "General",
                "summary": meta.summary if meta else "",
                "first_seen": dates[first_index],
                "last_seen": latest_active,
                "paper_total": paper_total,
                "counts": counts,
                "latest_active": latest_active,
                "latest_paper_ids": latest_paper_ids,
                "periods": {
                    period: _period_stats(counts, covered, length, first_index)
                    for period, length in PERIODS.items()
                },
            }
        )

    topics.sort(
        key=lambda value: (
            -value["periods"]["weekly"]["score"],
            -value["periods"]["weekly"]["count"],
            value["name"],
        )
    )

    result = {
        "generated_at": utc_now(),
        "model": cfg.model,
        "taxonomy_signature": cfg.signature,
        "taxonomy_size": len(cfg.board_topics),
        "areas": _ordered_areas(cfg),
        "dates": dates,
        "topics": topics,
        "sparse_days": _sparse_days(papers_by_date, classified_by_date, dates),
    }
    write_json(data_dir / "trends" / "trends.json", result)
    return result


def _ordered_areas(cfg: TopicConfig) -> list[str]:
    seen: list[str] = []
    for topic in cfg.board_topics:
        if topic.area not in seen:
            seen.append(topic.area)
    return seen


def _recent_paper_ids(
    dates: list[str], papers_by_day: dict[str, list[str]], *, limit: int
) -> list[str]:
    selected: list[str] = []
    seen: set[str] = set()
    for day in reversed(dates):
        for paper_id in reversed(papers_by_day.get(day, [])):
            if paper_id in seen:
                continue
            seen.add(paper_id)
            selected.append(paper_id)
            if len(selected) >= limit:
                return selected
    return selected


def _period_stats(
    counts: list[int], covered: list[bool], length: int, first_index: int
) -> dict:
    start = max(0, len(counts) - length)
    observed = sum(
        count for count, seen in zip(counts[start:], covered[start:], strict=True) if seen
    )
    current = _window_total(counts, covered, start, len(counts), length)
    is_new = first_index >= start
    prior = [] if current is None else _prior_windows(counts, covered, length)
    if current is None:
        current = float(observed)
    if is_new or not prior:
        score = round(math.log1p(current), 3)
        return {
            "count": observed,
            "baseline": 0.0,
            "change": round(current, 2),
            "score": score,
            "status": "new" if current else "fading",
        }
    previous = prior[0]
    baseline = statistics.fmean(prior)
    deviation = statistics.pstdev(prior) if len(prior) > 1 else 0.0
    burst = (current - baseline) / max(deviation, 1.0)
    velocity = (current - previous) / max(previous, 1.0)
    score = math.log1p(current) + max(-2.0, min(5.0, burst)) + max(-1.0, min(2.0, velocity))
    return {
        "count": observed,
        "baseline": round(baseline, 2),
        "change": round(current - previous, 2),
        "score": round(score, 3),
        "status": _status(current, previous, baseline, score),
    }


def _prior_windows(
    counts: list[int], covered: list[bool], length: int, windows: int = 3
) -> list[float]:
    prior: list[float] = []
    for index in range(1, windows + 1):
        stop = len(counts) - index * length
        if stop <= 0:
            break
        total = _window_total(counts, covered, max(0, stop - length), stop, length)
        if total is not None:
            prior.append(total)
    return prior


def _window_total(
    counts: list[int], covered: list[bool], start: int, stop: int, length: int
) -> float | None:
    days = sum(covered[start:stop])
    if days < max(1, length // 2):
        return None
    seen = zip(counts[start:stop], covered[start:stop], strict=True)
    return sum(count for count, ok in seen if ok) * length / days


def _sparse_days(
    papers_by_date: dict[str, int],
    classified_by_date: dict[str, int],
    dates: list[str],
) -> list[dict]:
    by_weekday: defaultdict[int, list[int]] = defaultdict(list)
    for day in dates:
        by_weekday[date.fromisoformat(day).weekday()].append(papers_by_date.get(day, 0))
    sparse = []
    for day in dates:
        peers = by_weekday[date.fromisoformat(day).weekday()]
        if len(peers) < 3:
            continue
        expected = statistics.median(peers)
        papers = papers_by_date.get(day, 0)
        classified = classified_by_date.get(day, papers)
        if expected and papers * 2 < expected:
            sparse.append(
                {
                    "date": day,
                    "papers": papers,
                    "classified": classified,
                    "expected": round(expected),
                }
            )
    return sparse


def _status(current: float, previous: float, baseline: float, score: float) -> str:
    if current == 0:
        return "fading"
    if current >= max(3, baseline * 2) and score >= 3:
        return "bursting"
    if current > previous or current > baseline * 1.25:
        return "rising"
    if current < previous or current < baseline * 0.75:
        return "fading"
    return "steady"
