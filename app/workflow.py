"""Who may do what, from which status. Pure functions, no I/O."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from app.reporting import Approver


@dataclass(frozen=True)
class Decision:
    allowed: bool
    status_after: Optional[str] = None
    step: Optional[str] = None
    decision: Optional[str] = None
    reason: str = ""


def deny(reason: str) -> Decision:
    return Decision(False, reason=reason)


def decide(action: str, quote: dict, user: Optional[Approver], rules: dict) -> Decision:
    specialist_role = rules["specialist_role"]
    status = quote["status"]
    if user is None:
        return deny("unknown user (X-User-Id not in approvers.csv)")
    if status == "duplicate":
        return deny(f"quote is a duplicate of {quote['duplicate_of']}; no approval request")

    if action == "signoff":
        if user.role != specialist_role:
            return deny(f"only a {specialist_role} can sign off")
        if status != "pending_signoff":
            return deny(f"signoff not allowed from status {status}")
        if rules.get("block_self_signoff") and quote.get("prepared_by") == user.approver_id:
            return deny("the specialist who prepared the draft cannot sign it off")
        after = "approved" if quote["routing"] == "specialist_only" else "pending_approval"
        return Decision(True, after, "signoff", "signed_off")

    if action == "approve":
        if status != "pending_approval":
            return deny(f"approve not allowed from status {status}")
        if user.approver_id != quote["approver_id"]:
            return deny(f"only the routed approver {quote['approver_id']} can approve")
        return Decision(True, "approved", "approval", "approved")

    if action == "reject":
        if status == "pending_signoff":
            if user.role != specialist_role:
                return deny(f"only a {specialist_role} can reject before signoff")
            return Decision(True, "rejected", "signoff", "rejected")
        if status == "pending_approval":
            if user.approver_id != quote["approver_id"]:
                return deny(f"only the routed approver {quote['approver_id']} can reject")
            return Decision(True, "rejected", "approval", "rejected")
        return deny(f"reject not allowed from status {status}")

    return deny(f"unknown action {action}")
