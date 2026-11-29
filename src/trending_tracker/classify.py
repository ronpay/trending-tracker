"""Classify arXiv papers into predefined topics (<255) using the OpenAI Decisions API."""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx
import yaml

from . import db
from .io import utc_now, write_json

API_URL = "https://api.openai.com/v1"
MAX_CHOICES = 255
MAX_QUESTIONS_PER_REQUEST = 400
# USD per million input tokens for gpt-6-luna on /v1/decisions (output tokens are free).
PRICE_PER_M = {"input": 0.10, "cached": 0.01, "cache_write": 0.125}


@dataclass(frozen=True)
class Topic:
    id: str
    name: str
    area: str
    summary: str
    scope: str = ""


@dataclass(frozen=True)
class TopicConfig:
    model: str
    question: str
    instructions: str
    topics: tuple[Topic, ...]
    max_workers: int = 12
    batch_size: int = 20
    min_confidence: float = 0.0
    other_topic_id: str | None = "other_ai"
    include_choice_descriptions: bool = False

    def render_guidelines(self) -> str:
        """Render the shared developer prompt prefix containing rules + topic catalog."""
        by_area: defaultdict[str, list[Topic]] = defaultdict(list)
        area_order: list[str] = []
        for topic in self.topics:
            if topic.area not in by_area:
                area_order.append(topic.area)
            by_area[topic.area].append(topic)

        lines = [self.instructions.strip(), "", "Topic Catalog (select one ID):"]
        for area in area_order:
            lines.append("")
            lines.append(f"## {area}")
            for topic in by_area[area]:
                detail = topic.scope.strip() or topic.summary.strip()
                lines.append(f"- `{topic.id}` ({topic.name}): {detail}")
        return "\n".join(lines)

    @property
    def signature(self) -> str:
        blob = json.dumps(
            [
                self.model,
                self.question,
                self.render_guidelines(),
                self.include_choice_descriptions,
                [topic.id for topic in self.topics],
            ],
            ensure_ascii=False,
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    @property
    def by_id(self) -> dict[str, Topic]:
        return {topic.id: topic for topic in self.topics}

    @property
    def board_topics(self) -> tuple[Topic, ...]:
        return tuple(topic for topic in self.topics if topic.id != self.other_topic_id)


def parse_topics(data: dict) -> TopicConfig:
    raw_topics = data.get("topics") or []
    topics = tuple(
        Topic(
            id=str(item["id"]).strip(),
            name=str(item["name"]).strip(),
            area=str(item.get("area") or "General").strip(),
            summary=str(item.get("summary") or "").strip(),
            scope=str(item.get("scope") or "").strip(),
        )
        for item in raw_topics
    )
    if len(topics) < 2:
        raise ValueError("topics.yaml: at least 2 topics are required for a Decisions choice question")
    if len(topics) > MAX_CHOICES:
        raise ValueError(
            f"topics.yaml: {len(topics)} topics defined, exceeding the Decisions API limit of {MAX_CHOICES}"
        )
    seen: set[str] = set()
    for topic in topics:
        if not topic.id:
            raise ValueError("topics.yaml: topic id must not be empty")
        if topic.id in seen:
            raise ValueError(f"topics.yaml: duplicate topic id {topic.id!r}")
        seen.add(topic.id)

    instructions = str(data.get("instructions") or "").strip()
    if not instructions:
        raise ValueError("topics.yaml: instructions are empty")
    question = str(data.get("question") or "").strip()
    if not question:
        raise ValueError("topics.yaml: question is empty")

    other_id = data.get("other_topic_id")
    other_topic_id = str(other_id).strip() if other_id else None
    if other_topic_id and other_topic_id not in seen:
        raise ValueError(f"topics.yaml: other_topic_id {other_topic_id!r} is not in topics")

    batch_size = max(1, min(MAX_QUESTIONS_PER_REQUEST, int(data.get("batch_size", 20))))

    return TopicConfig(
        model=str(data.get("model") or "gpt-6-luna").strip(),
        question=question,
        instructions=instructions,
        topics=topics,
        max_workers=max(1, int(data.get("max_workers", 12))),
        batch_size=batch_size,
        min_confidence=float(data.get("min_confidence", 0.0)),
        other_topic_id=other_topic_id,
        include_choice_descriptions=bool(data.get("include_choice_descriptions", False)),
    )


def load_topics(path: Path) -> TopicConfig:
    if not path.exists():
        raise FileNotFoundError(f"Topics config not found: {path}")
    return parse_topics(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def paper_text(paper: dict, index: int | None = None) -> str:
    cats = ", ".join(paper.get("categories", []))
    lines = []
    if index is not None:
        lines.append(f"[Paper {index} | {paper['id']}]")
    lines.append(f"Title: {paper['title']}")
    if cats:
        lines.append(f"Categories: {cats}")
    lines.append(f"Abstract: {paper.get('abstract', '')}")
    return "\n".join(lines)


def _choice_objects(cfg: TopicConfig) -> list[dict]:
    if cfg.include_choice_descriptions:
        return [{"value": topic.id, "description": topic.name} for topic in cfg.topics]
    return [{"value": topic.id} for topic in cfg.topics]


def request_body(
    cfg: TopicConfig,
    paper_or_batch: dict | list[dict],
    *,
    guidelines: str | None = None,
    choices: list[dict] | None = None,
) -> dict:
    """Build a /v1/decisions request for one paper or a packed batch of papers."""
    prefix = guidelines if guidelines is not None else cfg.render_guidelines()
    choice_list = choices if choices is not None else _choice_objects(cfg)
    batch = [paper_or_batch] if isinstance(paper_or_batch, dict) else list(paper_or_batch)
    if not batch:
        raise ValueError("request_body requires at least one paper")

    if len(batch) == 1:
        user_content = paper_text(batch[0])
        questions = [
            {
                "type": "choice",
                "name": batch[0]["id"],
                "instructions": cfg.question,
                "choices": choice_list,
            }
        ]
    else:
        user_content = "\n\n---\n\n".join(
            paper_text(paper, index=idx) for idx, paper in enumerate(batch, 1)
        )
        questions = [
            {
                "type": "choice",
                "name": paper["id"],
                "instructions": (
                    f"Select the single predefined AI research topic ID from the catalog "
                    f"that best matches Paper {idx} ({paper['id']})'s primary contribution."
                ),
                "choices": choice_list,
            }
            for idx, paper in enumerate(batch, 1)
        ]

    return {
        "model": cfg.model,
        "input": [
            {
                "role": "developer",
                "content": [
                    {
                        "type": "input_text",
                        "text": prefix,
                        "prompt_cache_breakpoint": {"mode": "explicit"},
                    }
                ],
            },
            {"role": "user", "content": user_content},
        ],
        "questions": questions,
        "prompt_cache_key": f"trending-tracker-{cfg.signature}",
        "prompt_cache_options": {"mode": "explicit"},
    }


def _parse_single_answer(valid_ids: dict[str, Topic], answer: dict | None) -> dict:
    if not answer or answer.get("type") != "choice":
        return {"topic_id": None, "confidence": None, "top_choices": []}
    choice = answer.get("choice")
    if choice not in valid_ids:
        return {"topic_id": None, "confidence": None, "top_choices": []}
    raw_conf = answer.get("confidence")
    confidence = round(float(raw_conf), 4) if raw_conf is not None else None
    probs = [
        (str(item["value"]), round(float(item["probability"]), 4))
        for item in (answer.get("probabilities") or [])
        if item.get("value") in valid_ids and item.get("probability") is not None
    ]
    probs.sort(key=lambda pair: (-pair[1], pair[0]))
    return {
        "topic_id": choice,
        "confidence": confidence,
        "top_choices": [[value, prob] for value, prob in probs[:3] if prob > 0],
    }


def parse_choice(cfg: TopicConfig, decision: dict) -> dict:
    """Extract a single choice answer from a 1-question Decisions response."""
    answers = decision.get("answers") or []
    return _parse_single_answer(cfg.by_id, answers[0] if answers else None)


def parse_batch_choices(
    cfg: TopicConfig, decision: dict, expected_ids: list[str]
) -> dict[str, dict]:
    """Extract `{arxiv_id: classification}` from a single- or multi-paper Decisions response."""
    valid_ids = cfg.by_id
    answers = decision.get("answers") or []
    by_name: dict[str, dict] = {}
    for idx, answer in enumerate(answers):
        name = answer.get("name")
        if name in expected_ids:
            by_name[name] = answer
        elif idx < len(expected_ids) and expected_ids[idx] not in by_name:
            by_name[expected_ids[idx]] = answer
    return {aid: _parse_single_answer(valid_ids, by_name.get(aid)) for aid in expected_ids}


class DecisionsError(RuntimeError):
    pass


class FatalDecisionsError(DecisionsError):
    """Retrying cannot help: bad API key, missing model access, or exhausted quota."""


class DecisionsClient(Protocol):
    def create(self, body: dict) -> dict: ...


class Decisions:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = API_URL,
        timeout: float = 90.0,
    ):
        self.api_key = api_key if api_key is not None else (os.environ.get("OPENAI_API_KEY") or None)
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        limits = httpx.Limits(max_connections=128, max_keepalive_connections=128)
        self._http = httpx.Client(
            base_url=base_url,
            timeout=timeout,
            headers=headers,
            limits=limits,
        )
        self.retries = 0
        self._lock = threading.Lock()
        self._cooldown_until = 0.0
        self._next_slot = 0.0
        self._min_interval = 0.0

    def close(self) -> None:
        self._http.close()

    def _pace(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                target = max(self._cooldown_until, self._next_slot)
                if now >= target:
                    if self._min_interval > 0:
                        self._next_slot = now + self._min_interval
                    return
                sleep_for = target - now
            time.sleep(min(sleep_for, 1.0))

    def _update_pacing(self, response: httpx.Response, tokens_used: int) -> None:
        limit_tokens = _header_int(response.headers.get("x-ratelimit-limit-tokens"))
        remaining_tokens = _header_int(response.headers.get("x-ratelimit-remaining-tokens"))
        reset_tokens = _parse_duration(response.headers.get("x-ratelimit-reset-tokens"))
        if not limit_tokens or tokens_used <= 0:
            return
        # Pace smoothly at ~92% of the account's TPM ceiling to avoid 429 bursts.
        safe_interval = (tokens_used / (limit_tokens * 0.92)) * 60.0
        with self._lock:
            self._min_interval = (
                safe_interval
                if self._min_interval == 0.0
                else (0.8 * self._min_interval + 0.2 * safe_interval)
            )
            if remaining_tokens is not None and remaining_tokens < tokens_used * 2 and reset_tokens:
                self._cooldown_until = max(self._cooldown_until, time.monotonic() + reset_tokens)

    def create(self, body: dict, attempts: int = 8) -> dict:
        last = ""
        for attempt in range(attempts):
            self._pace()
            wait = min(30.0, 0.8 * (2**attempt)) + random.uniform(0.0, 0.3)
            try:
                response = self._http.post("/decisions", json=body)
            except httpx.TransportError as exc:
                last = f"{type(exc).__name__}: {exc}"
                with self._lock:
                    self.retries += 1
            else:
                if response.status_code == 200:
                    payload = response.json()
                    used = int((payload.get("usage") or {}).get("input_tokens") or 0)
                    self._update_pacing(response, used)
                    return payload
                err = _error(response)
                if response.status_code in (401, 403) or err.get("code") == "insufficient_quota":
                    raise FatalDecisionsError(
                        f"HTTP {response.status_code}: {err.get('message') or response.text[:200]}"
                    )
                if response.status_code not in (408, 409, 429) and response.status_code < 500:
                    raise DecisionsError(
                        f"HTTP {response.status_code}: {err.get('message') or response.text[:200]}"
                    )
                last = f"HTTP {response.status_code}"
                reset_wait = _parse_duration(
                    response.headers.get("x-ratelimit-reset-tokens")
                ) or _parse_duration(response.headers.get("retry-after"))
                if response.status_code == 429 and reset_wait is not None:
                    wait = max(0.25, reset_wait) + random.uniform(0.05, 0.35)
                with self._lock:
                    self.retries += 1
                    if response.status_code == 429:
                        self._cooldown_until = max(self._cooldown_until, time.monotonic() + wait)
            if attempt + 1 < attempts:
                time.sleep(wait)
        raise DecisionsError(f"giving up after {attempts} attempts ({last})")


_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h)")


def _parse_duration(value: str | None) -> float | None:
    if not value:
        return None
    text = value.strip()
    try:
        return float(text)
    except ValueError:
        pass
    matches = _DURATION_RE.findall(text)
    if not matches:
        return None
    scale = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
    return sum(float(amount) * scale[unit] for amount, unit in matches)


def _header_int(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(value.strip())
    except ValueError:
        return None


def _error(response: httpx.Response) -> dict:
    try:
        return response.json().get("error") or {}
    except (ValueError, AttributeError):
        return {}


@dataclass
class Usage:
    requests: int = 0
    papers: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0

    def add(self, usage: dict, paper_count: int = 1) -> None:
        details = usage.get("input_tokens_details") or {}
        self.requests += 1
        self.papers += paper_count
        self.input_tokens += int(usage.get("input_tokens") or 0)
        self.cached_tokens += int(details.get("cached_tokens") or 0)
        self.cache_write_tokens += int(details.get("cache_write_tokens") or 0)

    @property
    def uncached_tokens(self) -> int:
        return max(0, self.input_tokens - self.cached_tokens - self.cache_write_tokens)

    @property
    def cost_usd(self) -> float:
        return (
            self.uncached_tokens * PRICE_PER_M["input"]
            + self.cached_tokens * PRICE_PER_M["cached"]
            + self.cache_write_tokens * PRICE_PER_M["cache_write"]
        ) / 1e6

    def describe(self) -> str:
        return (
            f"{self.papers:,} papers in {self.requests:,} requests, "
            f"{self.input_tokens:,} input tokens "
            f"({self.cached_tokens:,} cached, {self.cache_write_tokens:,} cache writes), "
            f"about ${self.cost_usd:.3f}"
        )


def classify_papers(
    papers: list[dict],
    con: sqlite3.Connection,
    cfg: TopicConfig,
    client: DecisionsClient,
    *,
    log: Callable[[str], None] = lambda _: None,
    checkpoint_every: int = 200,
    progress_every: int = 1000,
) -> tuple[dict[str, dict], Usage]:
    """Classify papers via SQLite cache or batched OpenAI Decisions API requests.

    Checkpoints fresh answers to SQLite periodically so interrupted backfills never lose work.
    """
    sig = cfg.signature
    unique_papers: dict[str, dict] = {paper["id"]: paper for paper in papers}
    results = db.get_classifications(con, sig, list(unique_papers))
    todo = [paper for aid, paper in unique_papers.items() if aid not in results]
    usage = Usage()
    if not todo:
        return results, usage

    guidelines = cfg.render_guidelines()
    choices = _choice_objects(cfg)
    batches = [todo[i : i + cfg.batch_size] for i in range(0, len(todo), cfg.batch_size)]
    pending_save: dict[str, dict] = {}
    failed = 0
    started = time.monotonic()
    next_progress = progress_every

    def flush() -> None:
        if pending_save:
            db.set_classifications(con, sig, pending_save)
            results.update(pending_save)
            pending_save.clear()

    def ask_batch(batch: list[dict]) -> tuple[dict[str, dict], dict]:
        body = request_body(cfg, batch, guidelines=guidelines, choices=choices)
        decision = client.create(body)
        parsed = parse_batch_choices(cfg, decision, [p["id"] for p in batch])
        return parsed, decision.get("usage") or {}

    def record(item: tuple[dict[str, dict], dict]) -> None:
        nonlocal next_progress
        parsed_map, raw_usage = item
        pending_save.update(parsed_map)
        usage.add(raw_usage, paper_count=len(parsed_map))
        if len(pending_save) >= checkpoint_every:
            flush()
        if progress_every and usage.papers >= next_progress:
            elapsed = max(0.001, time.monotonic() - started)
            rate = usage.papers / elapsed
            eta_min = max(0.0, (len(todo) - usage.papers) / max(rate, 0.001) / 60.0)
            log(
                f"classify: {usage.papers:,}/{len(todo):,} papers "
                f"({rate:.1f}/s, ~${usage.cost_usd:.3f}, ETA {eta_min:.1f}m)"
            )
            while next_progress <= usage.papers:
                next_progress += progress_every

    try:
        # First batch warms the explicit prompt cache prefix before fanning out.
        first = ask_batch(batches[0])
        record(first)
        details = first[1].get("input_tokens_details") or {}
        if not details.get("cached_tokens") and not details.get("cache_write_tokens"):
            log(
                "classify: warning — guidelines were not cached "
                "(explicit prefix caching requires >= 1,024 tokens)"
            )
        if len(batches) > 1:
            with ThreadPoolExecutor(max_workers=cfg.max_workers) as pool:
                future_to_batch = {pool.submit(ask_batch, batch): batch for batch in batches[1:]}
                try:
                    for future in as_completed(future_to_batch):
                        batch = future_to_batch[future]
                        try:
                            record(future.result())
                        except FatalDecisionsError:
                            raise
                        except DecisionsError as exc:
                            failed += len(batch)
                            if failed <= cfg.batch_size * 3:
                                log(f"classify: batch of {len(batch)} paper(s) failed: {exc}")
                except FatalDecisionsError:
                    for future in future_to_batch:
                        future.cancel()
                    raise
    except FatalDecisionsError as exc:
        log(f"classify stopped: {exc}")
        raise
    finally:
        flush()

    if failed:
        log(f"classify: {failed} paper(s) failed and were left unclassified")
    return results, usage


def build_daily_topics(
    day: str,
    papers: list[dict],
    classifications: dict[str, dict],
    cfg: TopicConfig,
    categories: list[str] | tuple[str, ...],
) -> dict:
    """Build one compact daily topic payload from papers + predefined-topic judgments."""
    by_topic: defaultdict[str, list[str]] = defaultdict(list)
    outliers: list[str] = []
    paper_index: dict[str, dict] = {}
    classified_count = 0

    for paper in sorted(papers, key=lambda item: item["id"]):
        aid = paper["id"]
        entry = classifications.get(aid)
        raw_topic = entry.get("topic_id") if entry else None
        confidence = entry.get("confidence") if entry else None
        if entry is not None:
            classified_count += 1

        assigned: str | None = raw_topic
        if assigned is None or assigned == cfg.other_topic_id:
            assigned = None
        elif confidence is not None and confidence < cfg.min_confidence:
            assigned = None

        if assigned is None:
            outliers.append(aid)
        else:
            by_topic[assigned].append(aid)

        paper_index[aid] = {
            "title": paper["title"],
            "url": paper.get("url", f"https://arxiv.org/abs/{aid}"),
            "primary_category": paper.get("primary_category", ""),
            "topic_id": raw_topic,
            "confidence": confidence,
        }

    topics = [
        {
            "topic_id": topic_id,
            "count": len(paper_ids),
            "paper_ids": paper_ids,
        }
        for topic_id, paper_ids in sorted(
            by_topic.items(), key=lambda pair: (-len(pair[1]), pair[0])
        )
    ]

    return {
        "date": day,
        "generated_at": utc_now(),
        "model": cfg.model,
        "taxonomy_signature": cfg.signature,
        "categories": list(categories),
        "paper_count": len(papers),
        "classified_count": classified_count,
        "outlier_count": len(outliers),
        "outlier_paper_ids": outliers,
        "topics": topics,
        "papers": paper_index,
    }


def write_daily_topics(
    day: str,
    papers: list[dict],
    classifications: dict[str, dict],
    cfg: TopicConfig,
    categories: list[str] | tuple[str, ...],
    topics_dir: Path,
) -> dict:
    payload = build_daily_topics(day, papers, classifications, cfg, categories)
    write_json(topics_dir / f"{day}.json", payload)
    return payload
