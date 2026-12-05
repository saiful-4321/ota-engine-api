from sqlalchemy import Column, String, BigInteger, Boolean, DECIMAL, TIMESTAMP
from databases.database import OtaDbBase


class FinReissueResidual(OtaDbBase):
    """
    A reissue residual (new fare lower than the old one), per old ticket. Schema owned by the back office
    migration (Finance/2026_11_28_000015_create_fin_reissue_residuals_table). Written by
    app/helpers/finance/residuals.py (the finance module uses plain SQL; this model is for reads / reference).

    Status: held (refundable, frozen on 2150) → pending_approval → settled;  forfeited (airline kept it, no entry)
    """
    __tablename__ = "fin_reissue_residuals"

    id                          = Column(BigInteger, primary_key=True, autoincrement=True)
    booking_id                  = Column(BigInteger, nullable=False, index=True)
    agency_id                   = Column(BigInteger, nullable=True, index=True)   # main agency the platform bills
    supplier_account_id         = Column(BigInteger, nullable=True, index=True)
    old_ticket_number           = Column(String(20), nullable=False)
    new_ticket_number           = Column(String(20), nullable=True)
    quote_id                    = Column(String(100), nullable=False)
    amount                      = Column(DECIMAL(18, 4), nullable=False)          # in currency_code
    currency_code               = Column(String(3), nullable=False, default="BDT")
    exchange_rate               = Column(DECIMAL(24, 12), nullable=False, default=1)
    amount_base                 = Column(DECIMAL(18, 4), nullable=False)          # BDT
    refundable                  = Column(Boolean, nullable=False, default=True)
    status                      = Column(String(20), nullable=False, default="held")
    agent_amount                = Column(DECIMAL(18, 4), nullable=True)
    company_amount              = Column(DECIMAL(18, 4), nullable=True)
    journal_entry_id            = Column(BigInteger, nullable=True)
    settlement_journal_entry_id = Column(BigInteger, nullable=True)
    approval_request_id         = Column(BigInteger, nullable=True)
    decided_by                  = Column(BigInteger, nullable=True)
    decided_at                  = Column(TIMESTAMP, nullable=True)
    reason                      = Column(String(500), nullable=True)
    created_at                  = Column(TIMESTAMP, nullable=True)
    updated_at                  = Column(TIMESTAMP, nullable=True)
