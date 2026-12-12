"""Reliability demo: runs every scenario by itself and writes outputs/reliability_report.md.

Usage:  python scripts/reliability_demo.py

Scenarios (all results are captured from real runs, nothing is hard-coded):
  1. Stock API mock at MOCK_FAILURE_RATE=0.1 -> retries happen and are logged, drafts still get stock data
  2. Stock API mock at MOCK_FAILURE_RATE=1   -> retries exhausted, drafts flagged, nothing raises
  3. PROCESSING_TIME=2026-10-12T15:00:00-05:00 -> reporting export older than 36h is flagged
  4. DQ-24102 vs DQ-24110 -> duplicate, no second stock lookup or approval request
  5. Roles via FastAPI TestClient on a temp database -> wrong approver 403, specialist signoff,
     routed approver 200, audit trail

The mock runs as a subprocess on a free port and is stopped at the end.
Does not write outputs/routing_results.json and does not change app code or data.
"""
from __future__ import annotations

import dataclasses
import logging
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_settings, parse_processing_time  # noqa: E402
from app.reporting import load_drafts, load_reporting_data  # noqa: E402
from app.routing import STOCK_UNAVAILABLE, process_drafts  # noqa: E402
from app.stock import StockClient  # noqa: E402

REPORT = ROOT / "outputs" / "reliability_report.md"
log = logging.getLogger("reliability_demo")


# ---------- helpers ----------

class Capture(logging.Handler):
    """Collects app.stock log lines so the report shows the real retry log."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())

    def take(self) -> list[str]:
        out, self.lines = self.lines, []
        return out


class CountingClient:
    """Wraps StockClient to count lookups and retries per call."""

    def __init__(self, client: StockClient):
        self.client, self.calls, self.results = client, 0, []

    def get_stock(self, parts):
        self.calls += 1
        r = self.client.get_stock(parts)
        self.results.append(r)
        return r


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_mock(failure_rate: str) -> tuple[subprocess.Popen, str]:
    port = free_port()
    env = {**os.environ, "PORT": str(port), "MOCK_FAILURE_RATE": failure_rate}
    proc = subprocess.Popen([sys.executable, str(ROOT / "data" / "mock_stock_api.py")], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:  # wait until the port accepts connections (any HTTP status counts)
        try:
            urllib.request.urlopen(url + "/v1/health", timeout=1).close()
            break
        except urllib.error.HTTPError:
            break
        except Exception:
            time.sleep(0.2)
    else:
        proc.kill()
        raise RuntimeError(f"mock stock API did not start on port {port}")
    log.info("Started mock stock API pid=%s on %s (MOCK_FAILURE_RATE=%s)", proc.pid, url, failure_rate)
    return proc, url


def stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    log.info("Stopped mock stock API pid=%s", proc.pid)


def has_flag(result: dict, reason_start: str, line=None) -> bool:
    return any(f["line"] == line and f["reason"].startswith(reason_start) for f in result["specialist_review_flags"])


# ---------- scenarios ----------

def scenario_retries(settings, data, drafts, url, cap: Capture) -> dict:
    """10% failures: run the batch until at least one retry is observed (max 10 passes)."""
    passes, all_lines, unavailable, retries, attempts = 0, [], 0, 0, 0
    results = []
    while passes < 10:
        passes += 1
        client = CountingClient(StockClient.from_settings(dataclasses.replace(settings, stock_api_url=url)))
        results = process_drafts(drafts, data, client, settings.processing_time, settings.rules)
        all_lines += cap.take()
        retries += sum(r.retries for r in client.results)
        attempts += sum(r.attempts for r in client.results)
        unavailable += sum(has_flag(r, STOCK_UNAVAILABLE) for r in results)
        if retries:
            break
    retry_lines = [l for l in all_lines if "retry" in l.lower()]
    ok = len(results) == len(drafts) and retries >= 1 and len(retry_lines) >= retries
    return {
        "name": "Stock API at 10% failure rate: retries",
        "tested": f"Processed all {len(drafts)} drafts against the mock with MOCK_FAILURE_RATE=0.1 "
                  f"({passes} pass{'es' if passes > 1 else ''} until a retry was seen).",
        "expected": "Some requests get 503; the client retries with backoff, honours retry_after_seconds, "
                    "logs every retry, and drafts still get stock data. No exception.",
        "actual": f"{attempts} stock requests, {retries} retries, {len(retry_lines)} retry log lines; "
                  f"{unavailable} draft(s) ended up flagged '{STOCK_UNAVAILABLE}'; {len(results)} results.",
        "log": all_lines,
        "pass": ok,
    }


def scenario_exhausted(settings, data, drafts, url, cap: Capture) -> dict:
    client = CountingClient(StockClient.from_settings(dataclasses.replace(settings, stock_api_url=url)))
    started = time.monotonic()
    error = None
    try:
        results = process_drafts(drafts, data, client, settings.processing_time, settings.rules)
    except Exception as exc:  # the point of the scenario is that this never happens
        results, error = [], repr(exc)
    elapsed = time.monotonic() - started
    lines = cap.take()
    flagged = [r["draft_id"] for r in results if has_flag(r, STOCK_UNAVAILABLE)]
    expected_flagged = [r["draft_id"] for r in results if r["status"] != "duplicate"]
    attempts = sorted({r.attempts for r in client.results})
    ok = (error is None and len(results) == len(drafts) and flagged == expected_flagged
          and attempts == [settings.rules["stock_api"]["max_retries"] + 1]
          and all(r["net_total"] is not None for r in results if r["status"] != "duplicate"))
    return {
        "name": "Stock API at 100% failure rate: retries exhausted",
        "tested": f"Processed all {len(drafts)} drafts against the mock with MOCK_FAILURE_RATE=1.",
        "expected": f"Each lookup makes {settings.rules['stock_api']['max_retries'] + 1} attempts, then the draft "
                    f"gets a quote-level flag '{STOCK_UNAVAILABLE}'. Pricing and routing still complete; nothing raises.",
        "actual": (f"Exception: {error}" if error else
                   f"{client.calls} lookups, attempts per lookup {attempts}, "
                   f"{sum(1 for l in lines if 'exhausted' in l)} 'retries exhausted' log lines, "
                   f"{len(flagged)} drafts flagged: {', '.join(flagged)}. Took {elapsed:.1f}s."),
        "log": lines[:8] + (["..."] if len(lines) > 8 else []),
        "pass": ok,
    }


def scenario_stale_export(settings, data, drafts, url) -> dict:
    later = parse_processing_time("2026-10-12T15:00:00-05:00")
    s = dataclasses.replace(settings, processing_time=later, stock_api_url=url)
    results = process_drafts(drafts, data, StockClient.from_settings(s), later, s.rules)
    baseline = process_drafts(drafts, data, StockClient.from_settings(s), settings.processing_time, s.rules)
    stale = [r["draft_id"] for r in results if has_flag(r, "reporting export is")]
    stale_before = [r["draft_id"] for r in baseline if has_flag(r, "reporting export is")]
    expected = [r["draft_id"] for r in results if r["status"] != "duplicate"]
    age_h = (later - data.exported_at).total_seconds() / 3600
    sample = next((f["reason"] for r in results for f in r["specialist_review_flags"]
                   if f["reason"].startswith("reporting export is")), "none")
    return {
        "name": "Stale reporting export",
        "tested": f"PROCESSING_TIME=2026-10-12T15:00:00-05:00; export taken {data.exported_at.isoformat()} "
                  f"({age_h:.1f}h earlier). Compared with the default 09:30 run.",
        "expected": "Every non-duplicate draft gets a quote-level stale export flag at 15:00 (export > 36h old); "
                    "none at 09:30 (31.5h old).",
        "actual": f"At 15:00: {len(stale)} drafts flagged ({', '.join(stale)}). At 09:30: {len(stale_before)} flagged. "
                  f"Flag text: \"{sample}\".",
        "log": [],
        "pass": stale == expected and not stale_before,
    }


def scenario_duplicate(settings, data, drafts, url) -> dict:
    pair = [d for d in drafts if d["draft_id"] in ("DQ-24102", "DQ-24110")]
    client = CountingClient(StockClient.from_settings(dataclasses.replace(settings, stock_api_url=url)))
    first, second = process_drafts(pair, data, client, settings.processing_time, settings.rules)
    ok = (first["status"] == "approver_required" and second["status"] == "duplicate"
          and second["duplicate_of"] == "DQ-24102" and second["approver_id"] is None and client.calls == 1)
    return {
        "name": "Duplicate draft (DQ-24102 vs DQ-24110)",
        "tested": "Processed DQ-24102 then DQ-24110 (same RFQ-1010 and lines, created 74 minutes apart).",
        "expected": "DQ-24102 is routed normally; DQ-24110 gets status duplicate, duplicate_of DQ-24102, no approver, "
                    "and no stock lookup or approval request of its own.",
        "actual": f"DQ-24102: {first['status']}, approver {first['approver_id']}. DQ-24110: {second['status']}, "
                  f"duplicate_of {second['duplicate_of']}, approver {second['approver_id']}. Stock lookups: {client.calls}.",
        "log": [],
        "pass": ok,
    }


def scenario_roles(settings, url) -> dict:
    from fastapi.testclient import TestClient

    from app.main import create_app

    steps, ok = [], True
    with tempfile.TemporaryDirectory() as tmp:
        s = dataclasses.replace(settings, stock_api_url=url, db_path=Path(tmp) / "demo.db")
        with TestClient(create_app(s)) as c:
            def call(user, action, quote, want):
                nonlocal ok
                r = c.post(f"/quotes/{quote}/{action}", headers={"X-User-Id": user})
                status = r.json().get("status") if r.status_code == 200 else r.json().get("detail")
                good = r.status_code == want
                ok &= good
                steps.append(f"{user} {action} {quote} -> HTTP {r.status_code} ({status}); expected {want}")

            routed = c.get("/quotes/DQ-24106").json()["approver_id"]
            steps.append(f"DQ-24106 routed approver: {routed} (U02 is out of office, backup U04)")
            ok &= routed == "U04"
            call("U04", "approve", "DQ-24106", 403)   # before specialist signoff
            call("U01", "signoff", "DQ-24106", 403)   # not a quote specialist
            call("S02", "signoff", "DQ-24106", 200)   # specialist signoff
            call("U02", "approve", "DQ-24106", 403)   # original approver, out of office
            call("U03", "approve", "DQ-24106", 403)   # wrong regional manager
            call("U04", "approve", "DQ-24106", 200)   # routed approver
            audit = c.get("/audit", params={"quote_id": "DQ-24106"}).json()
    trail = [f"{e['who']} {e['action']} {'allowed' if e['allowed'] else 'DENIED'} "
             f"{e['status_before']} -> {e['status_after']}" for e in audit]
    denied = sum(1 for e in audit if not e["allowed"])
    ok &= denied == 4 and audit[-1]["status_after"] == "approved"
    return {
        "name": "Roles and audit trail (FastAPI TestClient, temp database)",
        "tested": "On DQ-24106 ($47,652, Central): approve before signoff, signoff by a manager, specialist signoff, "
                  "approve by the out-of-office and the wrong manager, approve by the routed backup.",
        "expected": "Only S02 signoff and U04 approve succeed (200); the other 4 attempts get 403 and are audited "
                    "as denied; final status approved.",
        "actual": "; ".join(steps[1:]) + f". Audit entries: {len(audit)} ({denied} denied).",
        "log": ["Audit trail:"] + trail,
        "pass": ok,
    }


# ---------- report ----------

def write_report(rows: list[dict], settings, started: datetime) -> None:
    passed = sum(r["pass"] for r in rows)
    out = [
        "# Reliability report",
        "",
        f"Generated by `scripts/reliability_demo.py` on {started.isoformat(timespec='seconds')} (wall clock). "
        f"Default PROCESSING_TIME {settings.processing_time.isoformat()}. "
        f"**{passed}/{len(rows)} scenarios passed.**",
        "",
        "| # | Scenario | Result |",
        "|---|---|---|",
    ]
    out += [f"| {i} | {r['name']} | {'PASS' if r['pass'] else 'FAIL'} |" for i, r in enumerate(rows, 1)]
    for i, r in enumerate(rows, 1):
        out += ["", f"## {i}. {r['name']}: {'PASS' if r['pass'] else 'FAIL'}", "",
                f"- **Tested:** {r['tested']}", f"- **Expected:** {r['expected']}", f"- **Actual:** {r['actual']}"]
        if r["log"]:
            out += ["", "```"] + r["log"] + ["```"]
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text("\n".join(out) + "\n", encoding="utf-8")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cap = Capture()
    logging.getLogger("app.stock").addHandler(cap)
    started = datetime.now(timezone.utc)
    settings = load_settings()
    data = load_reporting_data(settings.data_dir)
    drafts = load_drafts(settings.data_dir)
    rows, procs = [], []
    try:
        proc, url = start_mock("0.1")
        procs.append(proc)
        rows.append(scenario_retries(settings, data, drafts, url, cap))
        rows.append(scenario_stale_export(settings, data, drafts, url))
        rows.append(scenario_duplicate(settings, data, drafts, url))
        rows.append(scenario_roles(settings, url))
        cap.take()
        stop(proc)

        proc, url = start_mock("1")
        procs.append(proc)
        rows.insert(1, scenario_exhausted(settings, data, drafts, url, cap))
    finally:
        for p in procs:
            stop(p) if p.poll() is None else None
    write_report(rows, settings, started)
    for r in rows:
        log.info("%s  %s", "PASS" if r["pass"] else "FAIL", r["name"])
    log.info("Wrote %s", REPORT.relative_to(ROOT))
    return 0 if all(r["pass"] for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
