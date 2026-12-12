"""Settings from environment variables and config/approval_rules.json."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROCESSING_TIME = "2026-10-12T09:30:00-05:00"
DEFAULT_STOCK_API_URL = "http://localhost:8080"


@dataclass(frozen=True)
class Settings:
    stock_api_url: str
    processing_time: datetime
    data_dir: Path
    rules: dict[str, Any]
    db_path: Path


def load_rules(path: Path | None = None) -> dict[str, Any]:
    path = path or ROOT / "config" / "approval_rules.json"
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def parse_processing_time(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("PROCESSING_TIME must include a UTC offset, e.g. -05:00")
    return dt


def load_settings() -> Settings:
    return Settings(
        stock_api_url=os.environ.get("STOCK_API_URL", DEFAULT_STOCK_API_URL).rstrip("/"),
        processing_time=parse_processing_time(
            os.environ.get("PROCESSING_TIME", DEFAULT_PROCESSING_TIME)
        ),
        data_dir=Path(os.environ.get("DATA_DIR", ROOT / "data")),
        rules=load_rules(),
        db_path=Path(os.environ.get("DB_PATH", ROOT / "quotes.db")),
    )
