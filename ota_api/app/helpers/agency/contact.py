"""app/helpers/agency/contact.py: how an agency reaches our team, and our accounts it can pay into.

Staff fill both in the back office: Company Settings (Help for agencies) and Finance, Bank Accounts (Show to agencies).
"""

from typing import Any, Dict, List

from app.helpers.finance.store import Store, finance_transaction


def our_team(store: Store) -> Dict[str, Any]:
    """Our phone, WhatsApp, email and working hours. What is not filled in is None."""
    row = store.row("SELECT support_phone AS phone, support_whatsapp AS whatsapp, support_email AS email, support_hours AS hours "
                    "FROM company_settings ORDER BY id LIMIT 1") or {}
    return {key: row.get(key) or None for key in ("phone", "whatsapp", "email", "hours")}


def bank_accounts() -> List[Dict[str, Any]]:
    """Only the accounts staff chose to show, and only what a payer needs."""
    with finance_transaction() as store:
        return store.rows("SELECT type, bank_name, account_name, account_number, routing_number FROM fin_bank_accounts "
                          "WHERE is_active = 1 AND show_to_agencies = 1 ORDER BY name")
