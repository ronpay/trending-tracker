"""Tests for config loading and OpenAI Decisions classification."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from trending_tracker import db
from trending_tracker.classify import (
    FatalDecisionsError,
    Usage,
    build_daily_topics,
    classify_papers,
    load_topics,
    parse_choice,
    parse_topics,
    request_body,
)
from trending_tracker.config import load_dotenv

CFG = parse_topics(
    {
        "model": "gpt-6-luna",
        "max_workers": 4,
        "batch_size": 2,
        "other_topic_id": "other_ai_research",
        "question": "Pick the best topic ID.",
        "instructions": "Classify each arXiv AI paper into one topic.",
        "topics": [
            {
                "id": "llm_reasoning",
                "name": "LLM Reasoning",
                "area": "LLMs",
                "summary": "Chain-of-thought and test-time compute.",
                "scope": "CoT, RLVR, search, PRMs.",
            },
            {
                "id": "vla_robotics",
                "name": "VLA Robotics",
                "area": "Robotics",
                "summary": "Vision-language-action robot policies.",
                "scope": "VLA policies, action tokenization.",
            },
            {
                "id": "other_ai_research",
                "name": "Other AI Research",
                "area": "Other",
                "summary": "Fallback catch-all.",
                "scope": "Use only if nothing fits.",
            },
        ],
    }
)


def _paper(pid: str, title: str = "Paper") -> dict:
    return {
        "id": pid,
        "title": title,
        "abstract": "An abstract describing the contribution.",
        "authors": ["Ada Researcher"],
        "categories": ["cs.AI"],
        "primary_category": "cs.AI",
        "published": "2026-11-26T12:00:00Z",
        "updated": "2026-11-26T12:00:00Z",
        "url": f"https://arxiv.org/abs/{pid}",
        "pdf_url": f"https://arxiv.org/pdf/{pid}",
    }


class FakeClient:
    """Answers from {arxiv_id: (choice_or_None, confidence)} supporting batched questions."""

    def __init__(self, answers: dict[str, tuple[str | None, float]], fail: set[str] | None = None):
        self.answers = answers
        self.fail = fail or set()
        self.calls: list[list[str]] = []
        self.lock = threading.Lock()

    def create(self, body: dict) -> dict:
        q_ids = [q["name"] for q in body["questions"]]
        with self.lock:
            self.calls.append(q_ids)
            first = len(self.calls) == 1
        if any(qid in self.fail for qid in q_ids):
            raise FatalDecisionsError("HTTP 401: bad key")
        answers = []
        for qid in q_ids:
            choice, conf = self.answers[qid]
            if choice is None:
                answers.append({"type": "refusal", "name": qid})
            else:
                answers.append(
                    {
                        "type": "choice",
                        "name": qid,
                        "choice": choice,
                        "confidence": conf,
                        "probabilities": [{"value": choice, "probability": conf}],
                    }
                )
        return {
            "model": body["model"],
            "answers": answers,
            "usage": {
                "input_tokens": 1500 + 400 * len(q_ids),
                "input_tokens_details": {
                    "cached_tokens": 0 if first else 1500,
                    "cache_write_tokens": 1500 if first else 0,
                },
            },
        }


def test_request_body_marks_guidelines_as_explicit_cached_prefix():
    body = request_body(CFG, _paper("2611.00001", "Chain of thought"))
    dev, user = body["input"]
    assert dev["role"] == "developer"
    assert dev["content"][0]["prompt_cache_breakpoint"] == {"mode": "explicit"}
    assert "llm_reasoning" in dev["content"][0]["text"]
    assert user["role"] == "user"
    assert user["content"].startswith("Title: Chain of thought")
    assert body["prompt_cache_options"] == {"mode": "explicit"}
    assert body["prompt_cache_key"].startswith("trending-tracker-")
    assert len(body["prompt_cache_key"]) <= 64
    q = body["questions"][0]
    assert q["type"] == "choice"
    assert [c["value"] for c in q["choices"]] == [
        "llm_reasoning",
        "vla_robotics",
        "other_ai_research",
    ]


def test_parse_topics_enforces_255_limit_and_uniqueness():
    too_many = {
        "instructions": "Classify.",
        "question": "Pick one.",
        "topics": [
            {"id": f"t_{i}", "name": f"Topic {i}", "area": "A", "summary": "S"} for i in range(256)
        ],
    }
    with pytest.raises(ValueError, match="255"):
        parse_topics(too_many)

    duplicate = {
        "instructions": "Classify.",
        "question": "Pick one.",
        "topics": [
            {"id": "dup", "name": "One", "area": "A", "summary": "S"},
            {"id": "dup", "name": "Two", "area": "A", "summary": "S"},
        ],
    }
    with pytest.raises(ValueError, match="duplicate"):
        parse_topics(duplicate)


def test_parse_choice_handles_valid_refusal_and_unknown():
    valid = parse_choice(
        CFG,
        {
            "answers": [
                {
                    "type": "choice",
                    "name": "topic",
                    "choice": "vla_robotics",
                    "confidence": 0.91234,
                    "probabilities": [
                        {"value": "vla_robotics", "probability": 0.91234},
                        {"value": "llm_reasoning", "probability": 0.08},
                        {"value": "other_ai_research", "probability": 0.0},
                    ],
                }
            ]
        },
    )
    assert valid["topic_id"] == "vla_robotics"
    assert valid["confidence"] == 0.9123
    assert valid["top_choices"] == [["vla_robotics", 0.9123], ["llm_reasoning", 0.08]]

    refusal = parse_choice(CFG, {"answers": [{"type": "refusal", "name": "topic"}]})
    assert refusal == {"topic_id": None, "confidence": None, "top_choices": []}


def test_classify_papers_caches_in_sqlite_and_tracks_usage():
    con = db.connect(":memory:")
    papers = [_paper(f"2611.0000{i}", f"Paper {i}") for i in range(5)]
    client = FakeClient({f"2611.0000{i}": ("llm_reasoning", 0.9) for i in range(5)})

    results, usage = classify_papers(papers, con, CFG, client, checkpoint_every=2)
    # 5 papers with batch_size=2 -> 3 batched requests (2 + 2 + 1)
    assert len(client.calls) == 3
    assert usage.requests == 3
    assert usage.papers == 5
    assert usage.cache_write_tokens == 1500
    assert usage.cached_tokens == 2 * 1500
    assert results["2611.00003"]["topic_id"] == "llm_reasoning"

    second = FakeClient({})
    results2, usage2 = classify_papers(papers, con, CFG, second)
    assert second.calls == []
    assert usage2.requests == 0
    assert results2 == results


def test_fatal_error_persists_completed_checkpoints():
    con = db.connect(":memory:")
    papers = [_paper("1", "ok1"), _paper("2", "ok2"), _paper("3", "bad")]
    client = FakeClient(
        {"1": ("llm_reasoning", 0.95), "2": ("vla_robotics", 0.9)},
        fail={"3"},
    )
    with pytest.raises(FatalDecisionsError):
        classify_papers(papers, con, CFG, client)
    cached = db.get_classifications(con, CFG.signature, ["1", "2", "3"])
    assert set(cached) == {"1", "2"}
    assert cached["1"]["topic_id"] == "llm_reasoning"


def test_build_daily_topics_maps_other_and_refusals_to_outliers():
    papers = [
        _paper("1", "CoT"),
        _paper("2", "VLA"),
        _paper("3", "Misc"),
        _paper("4", "Refused"),
    ]
    classifications = {
        "1": {"topic_id": "llm_reasoning", "confidence": 0.95, "top_choices": []},
        "2": {"topic_id": "vla_robotics", "confidence": 0.88, "top_choices": []},
        "3": {"topic_id": "other_ai_research", "confidence": 0.72, "top_choices": []},
        "4": {"topic_id": None, "confidence": None, "top_choices": []},
    }
    daily = build_daily_topics("2026-11-26", papers, classifications, CFG, ("cs.AI",))
    assert daily["paper_count"] == 4
    assert daily["outlier_paper_ids"] == ["3", "4"]
    assert {t["topic_id"]: t["paper_ids"] for t in daily["topics"]} == {
        "llm_reasoning": ["1"],
        "vla_robotics": ["2"],
    }
    assert daily["papers"]["1"]["title"] == "CoT"


def test_usage_cost_calculation():
    u = Usage()
    u.add(
        {
            "input_tokens": 6000,
            "input_tokens_details": {"cached_tokens": 4500, "cache_write_tokens": 0},
        }
    )
    assert u.uncached_tokens == 1500
    assert abs(u.cost_usd - (1500 * 0.10 + 4500 * 0.01) / 1e6) < 1e-12


def test_load_dotenv_does_not_overwrite_existing_env(tmp_path: Path, monkeypatch):
    import os

    env_file = tmp_path / ".env"
    env_file.write_text("TEST_A=from_file\nTEST_B='quoted'\n", encoding="utf-8")
    monkeypatch.setenv("TEST_A", "from_env")
    monkeypatch.delenv("TEST_B", raising=False)
    loaded = load_dotenv(env_file)
    assert loaded == ["TEST_B"]
    assert os.environ["TEST_A"] == "from_env"
    assert os.environ["TEST_B"] == "quoted"


def test_project_topics_yaml_is_valid_under_255_and_cacheable():
    cfg = load_topics(Path(__file__).parents[1] / "config" / "topics.yaml")
    assert 2 <= len(cfg.topics) <= 255
    assert cfg.other_topic_id == "other_ai"
    # Prompt caching needs at least 1,024 tokens (~4 chars/token).
    assert len(cfg.render_guidelines()) > 4500


def test_parse_duration():
    from trending_tracker.classify import _parse_duration

    assert _parse_duration("285ms") == pytest.approx(0.285)
    assert _parse_duration("1.5s") == pytest.approx(1.5)
    assert _parse_duration("1m2.5s") == pytest.approx(62.5)
    assert _parse_duration("3") == pytest.approx(3.0)
    assert _parse_duration(None) is None
