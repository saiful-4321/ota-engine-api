import uuid
from datetime import datetime
from sqlalchemy import Column, String, Integer, BigInteger, DECIMAL, TIMESTAMP, ForeignKey, CHAR
from sqlalchemy.orm import relationship
from databases.database import OtaDbBase


class AtAncillary(OtaDbBase):
    """
    Represents a purchased add-on service: seat selection, extra baggage,
    lounge access, meal, insurance, etc.

    Each ancillary has its own pricing and may be scoped to a specific
    passenger and/or segment.

    Stored in the backoffice table at_flight_ancillaries (one table for both apps).
    `ancillary_type` holds a FlightAncillaryTypeEnum value: seat, baggage, meal, wifi, lounge,
    priority_boarding, other. Status (backoffice values): confirmed, cancelled, refunded.
    """
    __tablename__ = "at_flight_ancillaries"

    id                 = Column(BigInteger, primary_key=True, autoincrement=True)
    uuid               = Column(String(36), default=lambda: str(uuid.uuid4()), unique=True, nullable=True)
    booking_id         = Column(BigInteger, ForeignKey("at_bookings.id", ondelete="CASCADE"), nullable=False, index=True)
    passenger_id       = Column(BigInteger, ForeignKey("at_booking_passengers.id", ondelete="CASCADE"), nullable=False, index=True)
    segment_id         = Column("flight_segment_id", BigInteger, ForeignKey("at_booking_segments.id", ondelete="CASCADE"), nullable=True, index=True)
    ancillary_type     = Column("type", String(255), nullable=False, default='other')
    code               = Column(String(255), nullable=True)          # e.g. 12A, IMS, XBAG
    description        = Column(String(255), nullable=True)
    quantity           = Column(Integer, nullable=False, default=1)
    status             = Column(String(255), nullable=False, default='confirmed')
    supplier_reference = Column("emd_number", String(255), nullable=True)   # EMD number or supplier reference
    supplier_cost      = Column(DECIMAL(12, 2), nullable=False, default=0)
    markup_amount      = Column(DECIMAL(12, 2), nullable=False, default=0)
    amount             = Column(DECIMAL(12, 2), nullable=False, default=0)
    currency_code      = Column(CHAR(3), nullable=False, default='BDT')
    created_at         = Column(TIMESTAMP, nullable=True, default=datetime.utcnow)
    updated_at         = Column(TIMESTAMP, nullable=True, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    booking   = relationship("AtBooking", back_populates="ancillaries")
    passenger = relationship("AtBookingPassenger")
    segment   = relationship("AtBookingSegment")
