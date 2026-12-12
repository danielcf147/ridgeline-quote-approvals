"""Line pricing, quote totals and effective discount. All money is Decimal."""
from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.models import Flag, PricedLine, PricedQuote
from app.reporting import ReportingData

CENT = Decimal("0.01")
ZERO = Decimal("0")
HUNDRED = Decimal("100")


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def price_line(draft: dict, line: dict, data: ReportingData, today: date) -> tuple[PricedLine, list[Flag]]:
    flags: list[Flag] = []
    n = line["line"]
    qty = int(line["quantity"])
    discount = Decimal(str(draft["proposed_discount_pct"])) / HUNDRED
    product = data.products.get(line["part_number"])

    if product is None:
        flags.append(Flag(n, f"part {line['part_number']} not in reporting database; line not priced"))
        return PricedLine(n, line["part_number"], qty, None, None, "unpriced", ZERO, ZERO), flags

    if product.status != "active":
        replaced = f", replaced by {product.replaced_by}" if product.replaced_by else ""
        flags.append(Flag(n, f"part is {product.status}{replaced}"))
    if line.get("unit") and line["unit"] != product.unit:
        flags.append(Flag(n, f"unit {line['unit']} on draft differs from catalog unit {product.unit}"))

    unit_price, source = product.list_price, "list"
    contracts = data.contract_for(draft["customer_id"], product.part_number)
    valid = [c for c in contracts if c.valid_from <= today <= c.valid_to]
    if valid:
        # If several are valid at once, the latest-starting one wins.
        unit_price, source = max(valid, key=lambda c: c.valid_from).contract_price, "contract"
    else:
        expired = [c for c in contracts if c.valid_to < today]
        if expired:
            last = max(expired, key=lambda c: c.valid_to)
            flags.append(Flag(n, f"contract price expired on {last.valid_to.isoformat()}; list price used"))

    list_total = money(product.list_price * qty)
    net_total = money(unit_price * qty * (1 - discount))
    return PricedLine(n, product.part_number, qty, product.list_price, unit_price, source, list_total, net_total), flags


def price_quote(draft: dict, data: ReportingData, today: date) -> PricedQuote:
    lines, flags = [], []
    for line in draft["lines"]:
        priced, line_flags = price_line(draft, line, data, today)
        lines.append(priced)
        flags.extend(line_flags)
    list_total = sum((l.list_total for l in lines), ZERO)
    net_total = sum((l.net_total for l in lines), ZERO)
    effective = (1 - net_total / list_total) if list_total > 0 else ZERO
    return PricedQuote(lines, list_total, net_total, effective, flags)
