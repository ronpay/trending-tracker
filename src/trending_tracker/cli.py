"""Command-line interface for trending-tracker."""

from __future__ import annotations

import argparse
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from . import db
from .classify import (
    Decisions,
    TopicConfig,
    classify_papers,
    load_topics,
    write_daily_topics,
)
from .config import Paths, load_dotenv, load_settings
from .fetch import FetchConfig, fetch_range, import_legacy_papers_dir
from .io import date_range, dated_files, parse_date
from .site import build_site
from .trends import calculate_trends


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trending-tracker",
        description="Track emerging AI research topics on arXiv via predefined taxonomy + OpenAI Decisions.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="Project root directory containing config/ and .env (default: current directory)",
    )
    parser.add_argument("--data-dir", type=Path, help="Override pipeline data directory")
    parser.add_argument("--site-dir", type=Path, help="Override generated site directory")
    parser.add_argument("--topics-config", type=Path, help="Override path to config/topics.yaml")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser("run", help="Run fetch, classify, trends, and site build")
    _date_arguments(run)
    run.add_argument("--categories", nargs="+", help="Override arXiv categories from settings.yaml")
    run.add_argument("--skip-fetch", action="store_true", help="Use papers already stored in SQLite")
    run.add_argument("--skip-classify", action="store_true", help="Skip OpenAI Decisions classification")
    run.add_argument("--max-results", type=int)
    run.add_argument("--request-delay", type=float)
    run.add_argument("--max-workers", type=int, help="Override parallel Decisions API workers")

    fetch = subparsers.add_parser("fetch", help="Fetch arXiv papers into SQLite cache")
    _date_arguments(fetch)
    fetch.add_argument("--categories", nargs="+", help="Override arXiv categories from settings.yaml")
    fetch.add_argument("--page-size", type=int)
    fetch.add_argument("--request-delay", type=float)
    fetch.add_argument("--max-results", type=int)

    classify_cmd = subparsers.add_parser(
        "classify", help="Classify stored papers via OpenAI Decisions and write data/topics/*.json"
    )
    _date_arguments(classify_cmd)
    classify_cmd.add_argument("--all", action="store_true", help="Classify every day stored in SQLite")
    classify_cmd.add_argument("--categories", nargs="+", help="Override arXiv categories")
    classify_cmd.add_argument("--max-workers", type=int, help="Override parallel Decisions API workers")

    subparsers.add_parser("trends", help="Calculate weekly and monthly topic momentum")
    subparsers.add_parser("build", help="Build the static website from committed data")
    subparsers.add_parser("topics", help="Validate and summarize config/topics.yaml")

    imp = subparsers.add_parser(
        "import-papers", help="Import legacy data/papers/YYYY-MM-DD.json files into SQLite"
    )
    imp.add_argument(
        "--papers-dir",
        type=Path,
        help="Directory holding legacy paper JSON files (default: <data-dir>/papers)",
    )
    imp.add_argument("--categories", nargs="+", help="Filter imported papers to these categories")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = args.root.resolve()
    load_dotenv(root / ".env")
    paths = Paths(
        root=root,
        data_dir_override=args.data_dir,
        site_dir_override=args.site_dir,
        topics_config_override=args.topics_config,
    )
    settings = load_settings(paths.settings)

    try:
        if args.command == "topics":
            _cmd_topics(paths)
        elif args.command == "import-papers":
            _cmd_import_papers(args, paths, settings)
        elif args.command == "fetch":
            _cmd_fetch(args, paths, settings)
        elif args.command == "classify":
            _cmd_classify(args, paths, settings)
        elif args.command == "trends":
            cfg = load_topics(paths.topics_config)
            result = calculate_trends(
                paths.data_dir,
                cfg,
                recent_papers_per_topic=int(settings["trends"]["recent_papers_per_topic"]),
            )
            print(f"Calculated {len(result['topics'])} topic trends across {len(result['dates'])} days")
            _report_sparse_days(result)
        elif args.command == "build":
            result = build_site(paths.data_dir, paths.site_dir)
            print(
                f"Built {result['topic_count']} topics and {result['paper_count']} linked papers "
                f"in {result['output']}"
            )
        elif args.command == "run":
            _cmd_run(args, paths, settings)
        return 0
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"error: {exc}\n")


def _cmd_topics(paths: Paths) -> None:
    cfg = load_topics(paths.topics_config)
    guidelines = cfg.render_guidelines()
    approx_tokens = len(guidelines) // 4
    areas: dict[str, int] = {}
    for topic in cfg.board_topics:
        areas[topic.area] = areas.get(topic.area, 0) + 1
    print(f"Taxonomy: {len(cfg.topics)} total choices ({len(cfg.board_topics)} board + catch-all)")
    print(f"Model: {cfg.model} | Signature: {cfg.signature} | Max choices limit: 255")
    print(f"Guidelines prefix: {len(guidelines):,} chars (~{approx_tokens:,} tokens)")
    for area, count in areas.items():
        print(f"  - {area}: {count}")


def _cmd_import_papers(args: argparse.Namespace, paths: Paths, settings: dict) -> None:
    papers_dir = args.papers_dir or (paths.data_dir / "papers")
    categories = tuple(args.categories or settings["categories"])
    con = db.connect(paths.db)
    try:
        counts = import_legacy_papers_dir(papers_dir, con, categories)
    finally:
        con.close()
    total = sum(counts.values())
    print(f"Imported {total:,} papers across {len(counts)} days from {papers_dir} into {paths.db}")


def _cmd_fetch(args: argparse.Namespace, paths: Paths, settings: dict) -> None:
    con = db.connect(paths.db)
    try:
        start, end = _dates(args, paths, con, settings)
        cfg = _fetch_config(args, settings)
        counts = fetch_range(start, end, con, cfg, log=log)
    finally:
        con.close()
    _report_counts("Fetched", counts)


def _cmd_classify(args: argparse.Namespace, paths: Paths, settings: dict) -> None:
    cfg = _load_topics_with_overrides(paths, args)
    categories = tuple(args.categories or settings["categories"])
    con = db.connect(paths.db)
    try:
        if args.all:
            days = db.list_stored_dates(con)
            if not days:
                raise FileNotFoundError(f"No fetched days in {paths.db}; run fetch first")
        else:
            start, end = _dates(args, paths, con, settings)
            days = [day.isoformat() for day in date_range(start, end)]
        _classify_days(days, con, cfg, categories, paths.topics_dir)
    finally:
        con.close()


def _cmd_run(args: argparse.Namespace, paths: Paths, settings: dict) -> None:
    started = time.monotonic()
    cfg = _load_topics_with_overrides(paths, args)
    categories = tuple(args.categories or settings["categories"])
    con = db.connect(paths.db)
    try:
        start, end = _dates(args, paths, con, settings)
        if not args.skip_fetch:
            counts = fetch_range(start, end, con, _fetch_config(args, settings), log=log)
            _report_counts("Fetched", counts)
        if not args.skip_classify:
            days = [day.isoformat() for day in date_range(start, end)]
            _classify_days(days, con, cfg, categories, paths.topics_dir)
    finally:
        con.close()

    trend_data = calculate_trends(
        paths.data_dir,
        cfg,
        recent_papers_per_topic=int(settings["trends"]["recent_papers_per_topic"]),
    )
    _report_sparse_days(trend_data)
    site = build_site(paths.data_dir, paths.site_dir)
    elapsed = time.monotonic() - started
    print(
        f"Run complete in {elapsed:.1f}s: {len(trend_data['topics'])} active topics, "
        f"{len(trend_data['dates'])} days, site at {site['output']}"
    )


def _classify_days(
    days: list[str],
    con,
    cfg: TopicConfig,
    categories: tuple[str, ...],
    topics_dir: Path,
) -> None:
    hydrated = db.hydrate_classifications_from_topic_files(con, topics_dir, cfg.signature)
    if hydrated:
        log(f"classify: hydrated {hydrated:,} cached classifications from {topics_dir}")

    cat_set = set(categories)
    papers_by_day: dict[str, list[dict]] = {}
    all_papers: list[dict] = []
    for day in days:
        day_papers = db.get_papers_for_day(con, day, cat_set)
        papers_by_day[day] = day_papers
        all_papers.extend(day_papers)

    client = Decisions()
    try:
        existing = db.get_classifications(con, cfg.signature, [p["id"] for p in all_papers])
        uncached_count = len({p["id"] for p in all_papers} - set(existing))
        if uncached_count > 0 and not client.api_key:
            raise RuntimeError(
                "OPENAI_API_KEY is not set (add it to .env locally or as a GitHub Actions secret)"
            )
        results, usage = classify_papers(all_papers, con, cfg, client, log=log)
        if client.retries:
            log(f"classify: {client.retries} retries (rate limits or transient errors)")
    finally:
        client.close()

    total_papers = 0
    total_outliers = 0
    for day in days:
        payload = write_daily_topics(day, papers_by_day[day], results, cfg, categories, topics_dir)
        total_papers += payload["paper_count"]
        total_outliers += payload["outlier_count"]

    cached_hits = len({p["id"] for p in all_papers}) - usage.papers
    log(
        f"classify: wrote {len(days)} day(s) ({total_papers:,} papers, "
        f"{total_outliers:,} outliers); {max(0, cached_hits):,} from cache, {usage.describe()}"
    )


def _load_topics_with_overrides(paths: Paths, args: argparse.Namespace) -> TopicConfig:
    cfg = load_topics(paths.topics_config)
    if getattr(args, "max_workers", None):
        cfg = TopicConfig(
            model=cfg.model,
            question=cfg.question,
            instructions=cfg.instructions,
            topics=cfg.topics,
            max_workers=max(1, int(args.max_workers)),
            batch_size=cfg.batch_size,
            min_confidence=cfg.min_confidence,
            other_topic_id=cfg.other_topic_id,
            include_choice_descriptions=cfg.include_choice_descriptions,
        )
    return cfg


def _fetch_config(args: argparse.Namespace, settings: dict) -> FetchConfig:
    fetch_cfg = settings["fetch"]
    categories = tuple(getattr(args, "categories", None) or settings["categories"])
    return FetchConfig(
        categories=categories,
        page_size=int(getattr(args, "page_size", None) or fetch_cfg["page_size"]),
        request_delay=float(
            fetch_cfg["request_delay"]
            if getattr(args, "request_delay", None) is None
            else args.request_delay
        ),
        timeout=float(fetch_cfg["timeout"]),
        max_results=getattr(args, "max_results", None),
        max_attempts=int(fetch_cfg["max_attempts"]),
        retry_delay=float(fetch_cfg["retry_delay"]),
        chunk_days=int(fetch_cfg["chunk_days"]),
    )


def _date_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--date", help="One YYYY-MM-DD date")
    parser.add_argument("--start", help="First YYYY-MM-DD date")
    parser.add_argument("--end", help="Last YYYY-MM-DD date (inclusive)")
    parser.add_argument(
        "--catch-up",
        action="store_true",
        help="Run from the newest stored day (with overlap) through yesterday UTC",
    )
    parser.add_argument(
        "--overlap-days",
        type=int,
        help="With --catch-up, how many recent days to re-ask for (default from settings.yaml)",
    )


def _catch_up_range(
    paths: Paths, con, end: date, overlap_days: int
) -> tuple[date, date]:
    if overlap_days < 1:
        raise ValueError("--overlap-days must be at least 1")
    start = end - timedelta(days=overlap_days - 1)
    stored_topic_dates = [parse_date(p.stem) for p in dated_files(paths.topics_dir)]
    stored_db_dates = [parse_date(day) for day in db.list_stored_dates(con)]
    candidates = stored_topic_dates + stored_db_dates
    latest = max(candidates) if candidates else None
    if latest and latest < start:
        start = latest
    stored_through = f"data stored through {latest}" if latest else "no data stored yet"
    print(f"Catching up {start} through {end} ({stored_through})")
    return start, end


def _dates(args: argparse.Namespace, paths: Paths, con, settings: dict) -> tuple[date, date]:
    if args.catch_up and (args.date or args.start or args.end):
        raise ValueError("Use --catch-up or explicit dates, not both")
    if args.date and (args.start or args.end):
        raise ValueError("Use --date or --start/--end, not both")
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    if args.catch_up:
        overlap = (
            args.overlap_days
            if args.overlap_days is not None
            else int(settings["fetch"]["overlap_days"])
        )
        return _catch_up_range(paths, con, yesterday, overlap)
    if args.date:
        target = parse_date(args.date)
        return target, target
    start = parse_date(args.start) if args.start else yesterday
    end = parse_date(args.end) if args.end else start
    if start > end:
        raise ValueError("Start date must not be after end date")
    return start, end


def _report_counts(action: str, counts: dict[str, int]) -> None:
    if len(counts) <= 10:
        for day, count in counts.items():
            print(f"{action} {count} papers for {day}")
    else:
        days = sorted(counts)
        print(
            f"{action} {sum(counts.values()):,} papers across {len(days)} days "
            f"({days[0]} .. {days[-1]})"
        )


def _report_sparse_days(trend_data: dict) -> None:
    for day in trend_data.get("sparse_days", []):
        if day["papers"] > day.get("classified", day["papers"]):
            print(
                f"warning: {day['date']} has {day['papers']} papers but only "
                f"{day['classified']} classified; re-run classify --date {day['date']}",
                file=sys.stderr,
            )
        else:
            print(
                f"warning: {day['date']} holds {day['papers']} papers, well under the "
                f"{day['expected']} its weekday usually carries; consider re-fetching it",
                file=sys.stderr,
            )


if __name__ == "__main__":
    sys.exit(main())
