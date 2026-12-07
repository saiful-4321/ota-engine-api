import uuid
from datetime import datetime
from sqlalchemy import Column, String, BigInteger, ForeignKey, DECIMAL, TIMESTAMP, CHAR, JSON, Text
from sqlalchemy.orm import relationship
from databases.database import OtaDbBase

class AtFlightReissue(OtaDbBase):
    """
    Records an exchange/reissue event: the ticket that was replaced, the new ticket, the new
    flights and what was collected. Schema owned by the backoffice migration
    (Flight/2026_08_21_000009_create_at_flight_reissues_table).

    Status (backoffice values): pending → completed | failed
    """
    __tablename__ = "at_flight_reissues"

    id                  = Column(BigInteger, primary_key=True, autoincrement=True)
    uuid                = Column(String(36), default=lambda: str(uuid.uuid4()), unique=True, nullable=True)
    booking_id          = Column(BigInteger, ForeignKey("at_bookings.id", ondelete="CASCADE"), nullable=False, index=True)
    # The ticket being reissued (backoffice column flight_ticket_id)
    original_ticket_id  = Column("flight_ticket_id", BigInteger, ForeignKey("at_flight_tickets.id", ondelete="CASCADE"), nullable=False, index=True)
    new_ticket_id       = Column(BigInteger, ForeignKey("at_flight_tickets.id", ondelete="SET NULL"), nullable=True, index=True)
    pricing_snapshot_id = Column(BigInteger, ForeignKey("at_pricing_snapshots.id", ondelete="SET NULL"), nullable=True, index=True)

    original_ticket_number = Column(String(255), nullable=True)
    new_ticket_number      = Column(String(255), nullable=True)
    new_segments           = Column(JSON, nullable=True)

    fare_difference     = Column(DECIMAL(12, 2), nullable=False, default=0)
    penalty_amount      = Column(DECIMAL(12, 2), nullable=False, default=0)
    tax_difference      = Column(DECIMAL(12, 2), nullable=False, default=0)
    # Our reissue fee for this ticket, always BDT (set by finance.booking.charge_extra when the fee is posted)
    service_fee       = Column(DECIMAL(12, 2), nullable=False, default=0)
    total_payable       = Column(DECIMAL(12, 2), nullable=False, default=0)
    currency            = Column(CHAR(3), nullable=False, default='USD')

    status              = Column(String(255), nullable=False, default='pending')
    supplier_reference  = Column(String(100), nullable=True)
    actioned_by         = Column(BigInteger, nullable=True)
    remarks             = Column(Text, nullable=True)
    processed_at        = Column(TIMESTAMP, nullable=True)

    created_at          = Column(TIMESTAMP, nullable=True, default=datetime.utcnow)
    updated_at          = Column(TIMESTAMP, nullable=True, default=datetime.utcnow, onupdate=datetime.utcnow)

    # ── Relationships ──────────────────────────────────────────────────────
    booking          = relationship("AtBooking", back_populates="flight_reissues")
    original_ticket  = relationship("AtFlightTicket", foreign_keys=[original_ticket_id])
    new_ticket       = relationship("AtFlightTicket", foreign_keys=[new_ticket_id])
    pricing_snapshot = relationship("AtPricingSnapshot")
