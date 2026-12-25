"""
app/services/otp.py

One-time codes for 2FA and forgotten passwords. A code has 6 digits and lives OTP_EXPIRES_TIME minutes from the
moment it is made. Wrong tries and sent codes are counted per user, so a code cannot be guessed.
"""

import secrets
from datetime import datetime, timedelta
from typing import Optional

from app.helpers.constants import MAX_OTP_LIMIT
from app.models.otadb.Otp import Otp as OtpModel, OtpStatus
from app.utils.redis_utils import RedisHelper
from config import DAILY_MAX_OTP, OTP_EXPIRES_TIME, RESEND_OTP_TIME

MAX_TRIES = 5
BLOCK_SECONDS = 15 * 60
DAY_SECONDS = 24 * 60 * 60

counters = RedisHelper()


class OTPFunctions:
    def __init__(self, db):
        self.db = db

    def create_otp(self, user) -> dict:
        """The code to send: the one still alive, or a new one. Every send counts towards the daily limit."""
        if counters.count_within(f"otp-sent:{user.id}", DAY_SECONDS) > DAILY_MAX_OTP:
            return {"status": 422, "message": MAX_OTP_LIMIT}

        existing = self._find(user.id, OtpStatus.Pending)
        if existing:
            return {"status": 409, "otp": existing.otp}

        otp = str(secrets.randbelow(900000) + 100000)
        expires_at = datetime.now() + timedelta(minutes=OTP_EXPIRES_TIME)
        self.db.add(OtpModel(to=user.email or user.phone, username=user.username, user_id=user.id, email=user.email,
                             phone=user.phone, otp=otp, status=int(OtpStatus.Pending), expires_at=expires_at,
                             expired_time=expires_at))
        self.db.commit()
        return {"status": 201, "otp": otp}

    def check_otp(self, otp: int, user_id: int, status: OtpStatus = OtpStatus.Pending) -> Optional[OtpModel]:
        """The user's live code, or None. The try is counted first, so many tries at once do not help."""
        tries = f"otp-tries:{user_id}"
        if counters.count_within(tries, BLOCK_SECONDS) > MAX_TRIES:
            return None
        found = self._find(user_id, status, otp)
        if found:
            counters.delete_key(tries)
        return found

    def use_up(self, otp: OtpModel) -> None:
        """A code works once."""
        otp.status = int(OtpStatus.Verified)
        otp.expires_at = datetime.now() - timedelta(seconds=1)
        self.db.commit()

    def can_regenerate_otp(self, user_id: int) -> bool:
        last = self.db.query(OtpModel).filter(OtpModel.user_id == user_id).order_by(OtpModel.id.desc()).first()
        return bool(last) and datetime.now() >= last.created_at + timedelta(seconds=RESEND_OTP_TIME)

    def _find(self, user_id: int, status: OtpStatus, otp: Optional[int] = None) -> Optional[OtpModel]:
        query = self.db.query(OtpModel).filter(OtpModel.user_id == user_id, OtpModel.status == int(status),
                                               OtpModel.expires_at >= datetime.now())
        if otp is not None:
            query = query.filter(OtpModel.otp == str(otp))
        return query.order_by(OtpModel.id.desc()).first()
