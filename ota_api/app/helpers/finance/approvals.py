"""
Checks that a money posting started in the back office was authorised by its approval request.

The back office runs the posting from inside the approval transaction, so the request is accepted while it
is pending (that transaction is about to mark it approved) or approved, and refused once it is rejected or
cancelled. Each approval posts once: callers key their entry on the approval request id.
"""

from typing import Optional, Tuple

from app.helpers.finance.store import Store
from app.helpers.finance.wallets import WalletError

OPEN_OR_APPROVED = ("pending", "approved")
WALLET_MODEL = "wallet"   # the back office's morph name for a wallet


def require(store: Store, approval_request_id: Optional[int], action: str, missing: Optional[str] = None,
            target: Optional[Tuple[str, int]] = None) -> None:
    """
    Raises 403 unless `approval_request_id` is a pending / approved request for `action`; with `target`
    (model type, id), only the approval of that very record counts: one loan's approval can't pay another.
    """
    if not approval_request_id:
        raise WalletError(missing or "This needs the approval request that authorised it.", code="no_approval",
                          http_status=403)
    row = store.row("SELECT status, action, approved_model_type, approved_model_id FROM approval_requests WHERE id = :id",
                    id=approval_request_id)
    if not row or row["action"] != action or row["status"] not in OPEN_OR_APPROVED or not _approves(row, target):
        raise WalletError(f"Approval request {approval_request_id} does not authorise this {action.replace('_', ' ')}.",
                          code="no_approval", http_status=403)


def _approves(row, target: Optional[Tuple[str, int]]) -> bool:
    if target is None:
        return True
    model_type, model_id = target
    return row["approved_model_type"] == model_type and str(row["approved_model_id"]) == str(model_id)
