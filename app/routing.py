"""Specialist flags, approval tier, approver resolution and duplicate detection."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional

from app.models import Flag, PricedQuote
from app.pricing import HUNDRED, price_quote
from app.reporting import ReportingData
from app.stock import StockClient, StockResult

STOCK_UNAVAILABLE = "stock unavailable after retries"


# ---------- approval tier and approver ----------

def select_tier(quote: PricedQuote, rules: dict[str, Any]) -> dict[str, Any]:
    """First matching tier wins; tiers are listed highest authority first."""
    pct = quote.effective_discount * HUNDRED  # unrounded
    for tier in rules["tiers"]:
        over = tier.get("when_discount_pct_over")
        at_least = tier.get("or_net_total_at_least")
        if over is None and at_least is None:
            return tier  # the default tier
        if over is not None and pct > Decimal(over):
            return tier
        if at_least is not None and quote.net_total >= Decimal(at_least):
            return tier
    raise ValueError("approval_rules.json needs a default tier with no conditions")


def find_approver(tier: dict, customer_region: str, data: ReportingData) -> Optional[str]:
    candidates = [
        a for a in data.approvers.values()
        if a.role == tier["approver_role"]
        and (not tier.get("match_customer_region") or a.region == customer_region)
    ]
    return sorted(candidates, key=lambda a: a.approver_id)[0].approver_id if candidates else None


def apply_backup(approver_id: str, data: ReportingData, today: date, max_hops: int) -> tuple[str, list[Flag]]:
    """Follow backup_approver_id while the approver is out of office today."""
    current, seen = approver_id, {approver_id}
    for _ in range(max_hops):
        a = data.approvers[current]
        if not a.is_out_of_office(today):
            return current, []
        nxt = a.backup_approver_id
        if not nxt or nxt in seen or nxt not in data.approvers:
            break
        current = nxt
        seen.add(nxt)
    if data.approvers[current].is_out_of_office(today):
        return current, [Flag(None, f"approver {current} is out of office and no available backup")]
    return current, []


# ---------- specialist flags ----------

def confidence_flags(draft: dict, rules: dict) -> list[Flag]:
    minimum = Decimal(str(rules["min_extraction_confidence"]))
    return [
        Flag(l["line"], f"extraction confidence {Decimal(str(l['extraction_confidence'])):.2f}")
        for l in draft["lines"]
        if Decimal(str(l["extraction_confidence"])) < minimum
    ]


def stock_flags(draft: dict, stock: StockResult, now: datetime, rules: dict) -> list[Flag]:
    if not stock.available:
        return [Flag(None, STOCK_UNAVAILABLE)]
    flags = []
    stale_after = timedelta(hours=rules["stale_stock_hours"])
    for l in draft["lines"]:
        pn = l["part_number"]
        if pn in stock.not_found or pn not in stock.items:
            flags.append(Flag(l["line"], "part not found in stock API"))
            continue
        reading = stock.items[pn]
        if reading.total <= 0:
            flags.append(Flag(l["line"], "out of stock in all warehouses"))
        age = now - datetime.fromisoformat(reading.as_of)
        if age > stale_after:
            flags.append(Flag(l["line"], f"stock reading is {_hours(age)}h old (as of {reading.as_of})"))
    return flags


def export_flags(data: ReportingData, now: datetime, rules: dict) -> list[Flag]:
    age = now - data.exported_at
    if age > timedelta(hours=rules["stale_export_hours"]):
        return [Flag(None, f"reporting export is {_hours(age)}h old (exported {data.exported_at.isoformat()}); prices must be confirmed")]
    return []


def _hours(delta: timedelta) -> str:
    return f"{delta.total_seconds() / 3600:.1f}".rstrip("0").rstrip(".")


# ---------- duplicates ----------

def line_signature(draft: dict) -> tuple:
    return tuple(sorted((l["part_number"], int(l["quantity"]), l.get("unit", "")) for l in draft["lines"]))


@dataclass
class _Seen:
    draft_id: str
    rfq_id: str
    signature: tuple
    created_at: datetime


def find_original(draft: dict, seen: list[_Seen], window_hours: int) -> Optional[str]:
    created = datetime.fromisoformat(draft["created_at"])
    sig = line_signature(draft)
    for s in seen:
        if s.rfq_id == draft["rfq_id"] and s.signature == sig:
            gap = created - s.created_at
            if timedelta(0) <= gap <= timedelta(hours=window_hours):
                return s.draft_id
    return None


# ---------- pipeline ----------

def _pct(fraction: Decimal) -> float:
    return float((fraction * HUNDRED).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def route_draft(draft: dict, data: ReportingData, stock: StockResult, now: datetime, rules: dict) -> dict:
    today = now.date()
    quote = price_quote(draft, data, today)
    flags: list[Flag] = list(quote.flags)
    flags += confidence_flags(draft, rules)
    flags += stock_flags(draft, stock, now, rules)

    customer = data.customers.get(draft["customer_id"])
    quote_flags: list[Flag] = export_flags(data, now, rules)
    approver_id = None
    tier = select_tier(quote, rules)
    if customer is None:
        quote_flags.append(Flag(None, f"customer {draft['customer_id']} not in reporting database"))
    if tier.get("approver_role"):
        base = find_approver(tier, customer.region if customer else "", data)
        if base is None:
            quote_flags.append(Flag(None, f"no {tier['approver_role']} found for this quote"))
        else:
            approver_id, backup_flags = apply_backup(base, data, today, rules["max_backup_hops"])
            quote_flags += backup_flags

    # Line flags in line order, then whole-quote flags.
    line_flags = sorted((f for f in flags if f.line is not None), key=lambda f: f.line)
    quote_flags = [f for f in flags if f.line is None] + quote_flags
    return {
        "draft_id": draft["draft_id"],
        "status": "approver_required" if tier.get("approver_role") else "specialist_only",
        "net_total": float(quote.net_total),
        "effective_discount_pct": _pct(quote.effective_discount),
        "approver_id": approver_id,
        "specialist_review_flags": [f.to_dict() for f in line_flags + quote_flags],
        "duplicate_of": None,
    }


def duplicate_result(draft: dict, original_id: str) -> dict:
    return {
        "draft_id": draft["draft_id"],
        "status": "duplicate",
        "net_total": None,
        "effective_discount_pct": None,
        "approver_id": None,
        "specialist_review_flags": [],
        "duplicate_of": original_id,
    }


def process_drafts(drafts: list[dict], data: ReportingData, stock_client: StockClient,
                   now: datetime, rules: dict) -> list[dict]:
    """Process drafts in the given order. Duplicates make no stock call and no approval request."""
    results, seen = [], []
    for draft in drafts:
        original = find_original(draft, seen, rules["duplicate_window_hours"])
        if original:
            results.append(duplicate_result(draft, original))
            continue
        stock = stock_client.get_stock([l["part_number"] for l in draft["lines"]])
        results.append(route_draft(draft, data, stock, now, rules))
        seen.append(_Seen(draft["draft_id"], draft["rfq_id"], line_signature(draft),
                          datetime.fromisoformat(draft["created_at"])))
    return results
