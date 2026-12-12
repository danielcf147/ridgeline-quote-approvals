"""Read-only loader for the nightly reporting export (data/reporting_db).

Files are opened in read mode only. Nothing in this service writes to the
reporting export or to SAP.
"""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class Product:
    part_number: str
    description: str
    unit: str
    list_price: Decimal
    status: str
    replaced_by: str


@dataclass(frozen=True)
class Customer:
    customer_id: str
    name: str
    region: str
    pricing_tier: str


@dataclass(frozen=True)
class ContractPrice:
    customer_id: str
    part_number: str
    contract_price: Decimal
    valid_from: date
    valid_to: date


@dataclass(frozen=True)
class Approver:
    approver_id: str
    name: str
    role: str
    region: str
    backup_approver_id: Optional[str]
    out_of_office_from: Optional[date]
    out_of_office_to: Optional[date]

    def is_out_of_office(self, today: date) -> bool:
        if self.out_of_office_from is None:
            return False
        end = self.out_of_office_to or self.out_of_office_from
        return self.out_of_office_from <= today <= end


@dataclass(frozen=True)
class ReportingData:
    products: dict[str, Product]
    customers: dict[str, Customer]
    contracts: dict[tuple[str, str], list[ContractPrice]]
    approvers: dict[str, Approver]
    exported_at: datetime

    def contract_for(self, customer_id: str, part_number: str) -> list[ContractPrice]:
        return self.contracts.get((customer_id, part_number), [])


def _rows(path: Path) -> list[dict[str, str]]:
    with open(path, "r", encoding="utf-8", newline="") as f:
        return [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]


def _date(value: str) -> Optional[date]:
    return date.fromisoformat(value) if value else None


def load_reporting_data(data_dir: Path) -> ReportingData:
    db = Path(data_dir) / "reporting_db"
    products = {
        r["part_number"]: Product(
            part_number=r["part_number"],
            description=r["description"],
            unit=r["unit"],
            list_price=Decimal(r["list_price"]),
            status=r["status"],
            replaced_by=r["replaced_by"],
        )
        for r in _rows(db / "products.csv")
    }
    customers = {
        r["customer_id"]: Customer(r["customer_id"], r["name"], r["region"], r["pricing_tier"])
        for r in _rows(db / "customers.csv")
    }
    contracts: dict[tuple[str, str], list[ContractPrice]] = {}
    for r in _rows(db / "contract_prices.csv"):
        cp = ContractPrice(
            customer_id=r["customer_id"],
            part_number=r["part_number"],
            contract_price=Decimal(r["contract_price"]),
            valid_from=date.fromisoformat(r["valid_from"]),
            valid_to=date.fromisoformat(r["valid_to"]),
        )
        contracts.setdefault((cp.customer_id, cp.part_number), []).append(cp)
    approvers = {
        r["approver_id"]: Approver(
            approver_id=r["approver_id"],
            name=r["name"],
            role=r["role"],
            region=r["region"],
            backup_approver_id=r["backup_approver_id"] or None,
            out_of_office_from=_date(r["out_of_office_from"]),
            out_of_office_to=_date(r["out_of_office_to"]),
        )
        for r in _rows(db / "approvers.csv")
    }
    with open(db / "export_metadata.json", "r", encoding="utf-8") as f:
        exported_at = datetime.fromisoformat(json.load(f)["exported_at"])
    return ReportingData(products, customers, contracts, approvers, exported_at)


def load_drafts(data_dir: Path) -> list[dict]:
    with open(Path(data_dir) / "draft_quotes.json", "r", encoding="utf-8") as f:
        return json.load(f)["drafts"]
