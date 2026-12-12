"""Approval policy: tiers, boundaries, backup approver, duplicates, stock retries."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.routing import STOCK_UNAVAILABLE, process_drafts, route_draft
from app.stock import StockClient
from tests.conftest import FakeStock, line, make_draft


def route(draft, data, stock, now, rules):
    return route_draft(draft, data, stock.get_stock([l["part_number"] for l in draft["lines"]]), now, rules)


# ---------- one test per tier ----------

def test_tier_specialist_only(data, stock, now, rules):
    r = route(make_draft(discount="8"), data, stock, now, rules)
    assert (r["status"], r["approver_id"], r["effective_discount_pct"]) == ("specialist_only", None, 8.0)


def test_tier_regional_manager_by_discount(data, stock, now, rules):
    r = route(make_draft(customer_id="C1002", discount="18"), data, stock, now, rules)  # West
    assert (r["status"], r["approver_id"]) == ("approver_required", "U01")


def test_tier_regional_manager_by_net_total(data, stock, now, rules):
    r = route(make_draft(customer_id="C1002", discount="5", lines=[line(qty=3000)]), data, stock, now, rules)
    assert r["net_total"] == 28500.00
    assert (r["status"], r["approver_id"]) == ("approver_required", "U01")


def test_tier_vp(data, stock, now, rules):
    r = route(make_draft(discount="30", lines=[line(qty=5000)]), data, stock, now, rules)
    assert (r["status"], r["approver_id"]) == ("approver_required", "U05")


# ---------- boundaries ----------

def test_exactly_15_pct_is_specialist_only(data, stock, now, rules):
    r = route(make_draft(discount="15"), data, stock, now, rules)
    assert r["effective_discount_pct"] == 15.0
    assert r["status"] == "specialist_only"


def test_just_over_15_pct_needs_regional_manager(data, stock, now, rules):
    r = route(make_draft(discount="15.01", lines=[line(qty=1000)]), data, stock, now, rules)
    assert r["effective_discount_pct"] == 15.01
    assert r["approver_id"] == "U01"


def test_exactly_25000_needs_regional_manager(data, stock, now, rules):
    r = route(make_draft(discount="0", lines=[line(qty=2500)]), data, stock, now, rules)
    assert r["net_total"] == 25000.00
    assert (r["status"], r["approver_id"]) == ("approver_required", "U01")


def test_just_under_25000_is_specialist_only(data, stock, now, rules):
    # 2500 x $10.00 with a 0.0004% discount: $24,999.90
    r = route(make_draft(discount="0.0004", lines=[line(qty=2500)]), data, stock, now, rules)
    assert r["net_total"] == 24999.90
    assert r["status"] == "specialist_only"


def test_exactly_25_pct_is_regional_manager_not_vp(data, stock, now, rules):
    r = route(make_draft(discount="25"), data, stock, now, rules)
    assert r["effective_discount_pct"] == 25.0
    assert r["approver_id"] == "U01"


def test_contract_price_counts_toward_effective_discount(drafts, data, stock, now, rules):
    dq24103 = next(d for d in drafts if d["draft_id"] == "DQ-24103")  # 22% proposed + contract prices
    r = route(dq24103, data, stock, now, rules)
    assert r["effective_discount_pct"] == 26.22
    assert r["approver_id"] == "U05"


# ---------- backup approver ----------

def test_out_of_office_regional_manager_routes_to_backup(data, stock, now, rules):
    # C1004 is Central; U02 is out of office 2026-10-12..16, backup U04
    r = route(make_draft(customer_id="C1004", discount="18"), data, stock, now, rules)
    assert r["approver_id"] == "U04"


def test_backup_not_used_when_approver_is_back(data, stock, settings, rules):
    from app.config import parse_processing_time
    later = parse_processing_time("2026-10-17T09:30:00-05:00")  # day after U02's leave ends
    r = route(make_draft(customer_id="C1004", discount="18"), data, stock, later, rules)
    assert r["approver_id"] == "U02"


def test_backup_chain_when_backup_is_also_out(data, stock, now, rules):
    import dataclasses
    from datetime import date
    data.approvers["U04"] = dataclasses.replace(
        data.approvers["U04"], out_of_office_from=date(2026, 10, 12), out_of_office_to=date(2026, 10, 12))
    r = route(make_draft(customer_id="C1004", discount="18"), data, stock, now, rules)
    assert r["approver_id"] == "U05"


# ---------- duplicates ----------

def test_duplicate_same_rfq_and_lines_within_24h(drafts, data, now, rules):
    stock = FakeStock()
    pair = [d for d in drafts if d["draft_id"] in ("DQ-24102", "DQ-24110")]
    results = process_drafts(pair, data, stock, now, rules)
    assert results[0]["status"] == "approver_required"
    assert results[1] == {
        "draft_id": "DQ-24110", "status": "duplicate", "net_total": None, "effective_discount_pct": None,
        "approver_id": None, "specialist_review_flags": [], "duplicate_of": "DQ-24102",
    }
    assert len(stock.calls) == 1  # no stock lookup and no second approval request for the duplicate


def test_same_rfq_after_24h_is_not_duplicate(data, stock, now, rules):
    first = make_draft("DQ-A", created_at="2026-10-10T08:00:00-05:00")
    second = make_draft("DQ-B", created_at="2026-10-12T09:00:00-05:00")
    results = process_drafts([first, second], data, stock, now, rules)
    assert results[1]["status"] != "duplicate"


def test_same_rfq_different_lines_is_not_duplicate(data, stock, now, rules):
    first = make_draft("DQ-A")
    second = make_draft("DQ-B", lines=[line(qty=11)])
    assert process_drafts([first, second], data, stock, now, rules)[1]["duplicate_of"] is None


# ---------- stock retries ----------

class _Stub(BaseHTTPRequestHandler):
    responses: list = []  # (code, body) popped per request; last one repeats
    hits = 0

    def do_GET(self):
        type(self).hits += 1
        code, body = self.responses[0] if len(self.responses) == 1 else self.responses.pop(0)
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture
def stub_server():
    def start(responses):
        handler = type("Stub", (_Stub,), {"responses": list(responses), "hits": 0})
        server = HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}", handler
    servers = []
    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def test_stock_retries_exhausted_flags_unavailable(stub_server, drafts, data, now, rules):
    url, handler = stub_server([(503, {"error": "service_unavailable", "retry_after_seconds": 2})])
    sleeps = []
    client = StockClient(url, sleep=sleeps.append)
    dq24101 = next(d for d in drafts if d["draft_id"] == "DQ-24101")
    [r] = process_drafts([dq24101], data, client, now, rules)  # must not raise
    assert handler.hits == 4  # 1 attempt + 3 retries
    assert sleeps == [2, 2, 2]  # retry_after_seconds wins over 0.5/1/2 backoff
    assert {"line": None, "reason": STOCK_UNAVAILABLE} in r["specialist_review_flags"]
    assert r["net_total"] == 435.23  # pricing still done from the reporting export


def test_stock_retry_then_success(stub_server):
    ok = {"items": [{"part_number": "RL1", "warehouses": {"DAL": 1}, "as_of": "2026-10-12T08:00:00-05:00"}],
          "not_found": []}
    url, handler = stub_server([(503, {"retry_after_seconds": 0}), (200, ok)])
    sleeps = []
    result = StockClient(url, sleep=sleeps.append).get_stock(["RL1"])
    assert result.available and result.retries == 1 and sleeps == [0.5]


def test_retry_after_is_capped(stub_server):
    url, _ = stub_server([(503, {"retry_after_seconds": 600})])
    sleeps = []
    StockClient(url, sleep=sleeps.append).get_stock(["RL1"])
    assert sleeps == [5, 5, 5]


def test_no_retry_on_4xx(stub_server):
    url, handler = stub_server([(400, {"error": "bad request"})])
    sleeps = []
    result = StockClient(url, sleep=sleeps.append).get_stock(["RL1"])
    assert not result.available and handler.hits == 1 and sleeps == []
