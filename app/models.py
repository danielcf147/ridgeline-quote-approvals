"""Plain data types shared across the service."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Optional


@dataclass(frozen=True)
class Flag:
    line: Optional[int]
    reason: str

    def to_dict(self) -> dict:
        return {"line": self.line, "reason": self.reason}


@dataclass
class PricedLine:
    line: int
    part_number: str
    quantity: int
    list_price: Optional[Decimal]
    unit_price: Optional[Decimal]  # contract or list, before the proposed discount
    price_source: str  # "contract", "list" or "unpriced"
    list_total: Decimal
    net_total: Decimal


@dataclass
class PricedQuote:
    lines: list[PricedLine]
    list_total: Decimal
    net_total: Decimal
    effective_discount: Decimal  # fraction, unrounded: 0.175 means 17.5%
    flags: list[Flag] = field(default_factory=list)
