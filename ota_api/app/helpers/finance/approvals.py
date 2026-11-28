"""
Checks that a money posting started in the back office was authorised by its approval request.

The back office runs the posting from inside the approval transaction, so the request is accepted while it
is pending (that transaction is about to mark it approved) or approved, and refused once it is rejected or
cancelled. Each approval posts once: callers key their entry on the approval request id.
"""

from typing import Optional

from app.helpers.finance.store import Store
from app.helpers.finance.wallets import WalletError

OPEN_OR_APPROVED = ("pending", "approved")


def require(store: Store, approval_request_id: Optional[int], action: str, missing: Optional[str] = None) -> None:
    """Raises 403 unless `approval_request_id` is a pending / approved request for `action`."""
    if not approval_request_id:
        raise WalletError(missing or "This needs the approval request that authorised it.", code="no_approval",
                          http_status=403)
    row = store.row("SELECT status, action FROM approval_requests WHERE id = :id", id=approval_request_id)
    if not row or row["action"] != action or row["status"] not in OPEN_OR_APPROVED:
        raise WalletError(f"Approval request {approval_request_id} does not authorise this {action.replace('_', ' ')}.",
                          code="no_approval", http_status=403)
