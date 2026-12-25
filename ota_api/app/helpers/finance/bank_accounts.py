"""
Our own bank accounts, cash boxes and mobile wallets (fin_bank_accounts). They share account 1100 in the chart;
each line on 1100 names the one the money went into or came out of, so every account has its own balance.

Until the first one is added in Finance → Bank Accounts, lines may leave it out. After that it is required.
"""

from typing import List, Optional

from app.helpers.finance.store import Store
from app.helpers.finance.wallets import WalletError

BANK = "1100"


def check(store: Store, bank_account_ids: List[Optional[int]], only_bank_lines: bool = False) -> None:
    """
    Checks the accounts named by an entry's 1100 lines (called by journal.post): each must be in use, and none may
    be missing. Only a move within 1100 may leave one out: that gives money from before the setup its account.
    """
    for bank_account_id in filter(None, bank_account_ids):
        if not store.scalar("SELECT id FROM fin_bank_accounts WHERE id = :id AND is_active = 1", id=bank_account_id):
            raise WalletError("That bank account does not exist or is not active.", code="bad_bank_account", http_status=409)
    if None in bank_account_ids and not only_bank_lines \
            and store.scalar("SELECT id FROM fin_bank_accounts WHERE is_active = 1 LIMIT 1"):
        raise WalletError("This request does not say which bank, cash or mobile account the money moves through. "
                          "Reject it and make it again with the account chosen.", code="no_bank_account", http_status=409)
