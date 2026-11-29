"""Project paths, .env loading, and YAML settings."""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass
from pathlib import Path

import yaml

DEFAULT_CATEGORIES = (
    "cs.CV",
    "cs.AI",
    "cs.LG",
    "cs.CL",
    "cs.RO",
)

DEFAULTS: dict = {
    "categories": list(DEFAULT_CATEGORIES),
    "fetch": {
        "page_size": 200,
        "request_delay": 3.0,
        "timeout": 45.0,
        "max_attempts": 4,
        "retry_delay": 5.0,
        "overlap_days": 5,
        "chunk_days": 7,
    },
    "trends": {
        "recent_papers_per_topic": 12,
    },
}


def _merge(base: dict, override: dict | None) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


@dataclass(frozen=True)
class Paths:
    root: Path
    data_dir_override: Path | None = None
    site_dir_override: Path | None = None
    topics_config_override: Path | None = None

    @property
    def settings(self) -> Path:
        return self.root / "config" / "settings.yaml"

    @property
    def topics_config(self) -> Path:
        return self.topics_config_override or (self.root / "config" / "topics.yaml")

    @property
    def data_dir(self) -> Path:
        return self.data_dir_override or (self.root / "data")

    @property
    def db(self) -> Path:
        return self.data_dir / "cache.sqlite"

    @property
    def topics_dir(self) -> Path:
        return self.data_dir / "topics"

    @property
    def trends_file(self) -> Path:
        return self.data_dir / "trends" / "trends.json"

    @property
    def site_dir(self) -> Path:
        return self.site_dir_override or (self.root / "site")


def load_dotenv(path: Path) -> list[str]:
    """Load KEY=VALUE lines from a .env file into the environment.

    Variables already set in the environment (such as GitHub Actions secrets) take precedence.
    Returns the names of variables loaded from the file.
    """
    if not path.exists():
        return []
    loaded: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        if key and value and not os.environ.get(key):
            os.environ[key] = value
            loaded.append(key)
    return loaded


def load_settings(path: Path) -> dict:
    user = None
    if path.exists():
        user = yaml.safe_load(path.read_text(encoding="utf-8"))
    return _merge(DEFAULTS, user)
