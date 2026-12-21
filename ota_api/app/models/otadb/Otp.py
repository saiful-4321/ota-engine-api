# models.Otp.py
from datetime import datetime
from enum import IntEnum

from sqlalchemy import BigInteger, Column, DateTime, Integer, String

from databases.database import OtaDbBase


class OtpStatus(IntEnum):
    """The numbers of the back office's OtpStatusEnum; both applications share the table."""
    Pending = 0
    Verified = 1


class Otp(OtaDbBase):
    __tablename__ = "otps"

    id = Column(Integer, primary_key=True)
    to = Column(String)
    username = Column(String, index=True)
    user_id = Column(BigInteger, index=True)
    email = Column(String, index=True)
    phone = Column(String)
    otp = Column(String)
    status = Column(Integer, default=OtpStatus.Pending, index=True)
    expired_time = Column(DateTime)
    expires_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
