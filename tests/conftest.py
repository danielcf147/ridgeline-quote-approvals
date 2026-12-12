"""Shared fixtures. Tests never call the real stock API unless they start their own stub."""
from __future__ import annotations

import copy
import dataclasses
import json
from decimal import Decimal

import pytest

from app.config import ROOT, load_settings, parse_processing_time
from app.reporting import Product, load_drafts, load_reporting_data
from app.stock import StockReading, StockResult

FRESH = "2026-10-12T08:00:00-05:00"


class FakeStock:
    """Stands in for StockClient: answers from data/stock_fixture.json, counts calls."""

    def __init__(self, extra: dict | None = None, available: bool = True):
        with open(ROOT / "data" / "stock_fixture.json", "r", encoding="utf-8") as f:
            self.fixture = json.load(f)
        self.fixture.update(extra or {})
        self.available = available
        self.calls: list[list[str]] = []

    def get_stock(self, part_numbers):
        self.calls.append(list(part_numbers))
        if not self.available:
            return StockResult(False, attempts=4, retries=3, error="HTTP 503")
        items = {p: StockReading(p, self.fixture[p]["warehouses"], self.fixture[p]["as_of"])
                 for p in part_numbers if p in self.fixture}
        return StockResult(True, items=items, not_found={p for p in part_numbers if p not in self.fixture})


@pytest.fixture
def settings(tmp_path):
    s = load_settings()
    return dataclasses.replace(s, processing_time=parse_processing_time("2026-10-12T09:30:00-05:00"),
                               db_path=tmp_path / "test.db")


@pytest.fixture
def rules(settings):
    return copy.deepcopy(settings.rules)


@pytest.fixture
def now(settings):
    return settings.processing_time


@pytest.fixture
def drafts():
    return load_drafts(ROOT / "data")


@pytest.fixture
def data():
    """Real reporting export plus one synthetic part (TEST-10, list $10.00, in stock) for exact-boundary tests."""
    d = load_reporting_data(ROOT / "data")
    d.products["TEST-10"] = Product("TEST-10", "Synthetic test part", "EA", Decimal("10.00"), "active", "")
    return d


@pytest.fixture
def stock():
    return FakeStock(extra={"TEST-10": {"part_number": "TEST-10", "warehouses": {"DAL": 99999}, "as_of": FRESH}})


def make_draft(draft_id="DQ-T1", rfq_id="RFQ-T1", customer_id="C1002", discount="0", lines=None,
               created_at="2026-10-12T09:00:00-05:00", prepared_by="S01"):
    """C1002 (West) and C1004 (Central) are standard-tier customers: list price only."""
    return {
        "draft_id": draft_id, "rfq_id": rfq_id, "customer_id": customer_id, "created_at": created_at,
        "prepared_by": prepared_by, "proposed_discount_pct": discount,
        "lines": lines or [{"line": 1, "part_number": "TEST-10", "quantity": 10, "unit": "EA",
                            "extraction_confidence": 0.97}],
    }


def line(part="TEST-10", qty=10, n=1, conf=0.97, unit="EA"):
    return {"line": n, "part_number": part, "quantity": qty, "unit": unit, "extraction_confidence": conf}
