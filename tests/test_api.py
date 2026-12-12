"""API roles, status checks and audit trail, via TestClient on a temp database."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.routing import process_drafts
from tests.conftest import FakeStock


@pytest.fixture
def client(settings):
    def seeder(s, data):
        from app.reporting import load_drafts
        drafts = load_drafts(s.data_dir)
        return drafts, process_drafts(drafts, data, FakeStock(), s.processing_time, s.rules)

    with TestClient(create_app(settings, seeder=seeder)) as c:
        yield c


def act(client, quote_id, action, user):
    headers = {"X-User-Id": user} if user is not None else {}
    return client.post(f"/quotes/{quote_id}/{action}", headers=headers)


def test_lists_all_quotes_in_order(client):
    quotes = client.get("/quotes").json()
    assert [q["draft_id"] for q in quotes][:2] == ["DQ-24101", "DQ-24102"]
    assert len(quotes) == 10
    assert client.get("/quotes/DQ-24110").json()["status"] == "duplicate"
    assert client.get("/quotes/NOPE").status_code == 404


def test_full_flow_specialist_then_routed_approver(client):
    # DQ-24106: $47,652, Central, U02 out of office -> routed to backup U04
    assert client.get("/quotes/DQ-24106").json()["approver_id"] == "U04"
    assert act(client, "DQ-24106", "approve", "U04").status_code == 403  # not signed off yet
    r = act(client, "DQ-24106", "signoff", "S02")
    assert r.status_code == 200 and r.json()["status"] == "pending_approval"
    assert act(client, "DQ-24106", "approve", "U02").status_code == 403  # original approver, out of office
    r = act(client, "DQ-24106", "approve", "U04")
    assert r.status_code == 200 and r.json()["status"] == "approved"
    assert [a["decision"] for a in r.json()["approvals"]] == ["signed_off", "approved"]


def test_only_specialist_can_sign_off(client):
    r = act(client, "DQ-24101", "signoff", "U01")
    assert r.status_code == 403


def test_specialist_only_quote_is_approved_at_signoff(client):
    r = act(client, "DQ-24101", "signoff", "S03")
    assert r.json()["status"] == "approved"
    assert act(client, "DQ-24101", "signoff", "S03").status_code == 403  # not from approved


def test_wrong_approver_gets_403_and_is_audited(client):
    act(client, "DQ-24102", "signoff", "S01")
    r = act(client, "DQ-24102", "approve", "U03")  # East RM; quote is routed to U01 (West)
    assert r.status_code == 403
    audit = client.get("/audit", params={"quote_id": "DQ-24102"}).json()
    denied = audit[-1]
    assert denied["who"] == "U03" and denied["action"] == "approve" and denied["allowed"] is False
    assert denied["status_before"] == denied["status_after"] == "pending_approval"


def test_unknown_or_missing_user_is_403_and_audited(client):
    assert act(client, "DQ-24101", "signoff", "X99").status_code == 403
    assert act(client, "DQ-24101", "signoff", None).status_code == 403
    audit = client.get("/audit", params={"quote_id": "DQ-24101"}).json()
    assert [(e["who"], e["allowed"]) for e in audit[-2:]] == [("X99", False), (None, False)]


def test_duplicate_accepts_no_actions(client):
    assert act(client, "DQ-24110", "signoff", "S01").status_code == 403


def test_reject_by_routed_approver(client):
    act(client, "DQ-24104", "signoff", "S01")
    r = act(client, "DQ-24104", "reject", "U05")
    assert r.status_code == 200 and r.json()["status"] == "rejected"


def test_audit_trail_records_who_what_when_before_after(client):
    act(client, "DQ-24102", "signoff", "S01")
    act(client, "DQ-24102", "approve", "U01")
    audit = client.get("/audit", params={"quote_id": "DQ-24102"}).json()
    steps = [(e["who"], e["action"], e["status_before"], e["status_after"]) for e in audit]
    assert steps == [
        ("system", "seed", None, "pending_signoff"),
        ("S01", "signoff", "pending_signoff", "pending_approval"),
        ("U01", "approve", "pending_approval", "approved"),
    ]
    assert all(e["when"] for e in audit)
