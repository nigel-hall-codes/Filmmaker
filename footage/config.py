"""Loads config.toml, and secrets from .env."""

import os
import tomllib
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_DIR / "config.toml"
ENV_PATH = PROJECT_DIR / ".env"


@dataclass(frozen=True)
class DescribeConfig:
    model: str = "claude-haiku-5-5"
    effort: str = "low"
    rich_model: str = "claude-sonnet-5-5"
    rich_effort: str = "medium"
    frame_interval: float = 4.0
    max_frames: int = 30
    frame_size: int = 768
    whisper_model: str = "large-v3-turbo"
    parallel: int = 4
    local_model: str = "qwen3-vl:8b-instruct"
    ollama_url: str = "http://127.0.0.1:11434"
    local_context: int = 28672
    local_max_frames: int = 16


@dataclass(frozen=True)
class Config:
    camera_label: str
    library_root: Path
    max_disk_used: float
    earliest_valid_date: date
    events: dict[str, str]
    backup_remote: str
    describe: DescribeConfig = field(default_factory=DescribeConfig)

    @property
    def pipeline_dir(self) -> Path:
        """Import log, sidecars, frames (and later the catalog), kept apart from the footage folders."""
        return self.library_root / "_pipeline"


def load(path: Path = CONFIG_PATH) -> Config:
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    earliest = raw["library"]["earliest_valid_date"]
    if not isinstance(earliest, date):
        raise ValueError(f"{path}: earliest_valid_date must be a bare date like 2026-01-01, not in quotes")
    return Config(
        camera_label=raw["camera"]["label"],
        library_root=Path(raw["library"]["root"]),
        max_disk_used=float(raw["library"]["max_disk_used"]),
        earliest_valid_date=earliest,
        events={str(day): str(name) for day, name in raw.get("events", {}).items()},
        backup_remote=raw["backup"]["remote"],
        describe=DescribeConfig(**raw.get("describe", {})),
    )


def load_env_file(path: Path = ENV_PATH) -> None:
    """Put KEY=VALUE lines from .env into the environment, without overriding variables already set."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))
