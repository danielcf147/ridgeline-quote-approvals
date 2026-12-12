"""Process data/draft_quotes.json in order and write outputs/routing_results.json.

Usage:  python scripts/process_drafts.py
Env:    STOCK_API_URL (default http://localhost:8080)
        PROCESSING_TIME (default 2026-10-12T09:30:00-05:00)
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_settings  # noqa: E402
from app.reporting import load_drafts, load_reporting_data  # noqa: E402
from app.routing import process_drafts  # noqa: E402
from app.stock import StockClient  # noqa: E402


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    data = load_reporting_data(settings.data_dir)
    drafts = load_drafts(settings.data_dir)
    client = StockClient.from_settings(settings)
    logging.info("Processing %d drafts at %s against %s", len(drafts),
                 settings.processing_time.isoformat(), settings.stock_api_url)

    results = process_drafts(drafts, data, client, settings.processing_time, settings.rules)

    out = ROOT / "outputs" / "routing_results.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    logging.info("Wrote %d results to %s", len(results), out.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
