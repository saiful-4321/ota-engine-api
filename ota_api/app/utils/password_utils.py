# app/utils/password_utils.py
# Shared bcrypt password hashing utility (rounds=12, $2b$ hashes).
# Laravel's bcrypt verifier accepts both $2b$ and $2y$ prefixes, and the bcrypt library
# verifies Laravel's $2y$ hashes, so passwords are interchangeable with the backoffice.
#
# Uses the bcrypt library directly: passlib 1.7.4's bcrypt backend self-test crashes on
# bcrypt >= 4.1 ("password cannot be longer than 72 bytes"), which broke every login.

import bcrypt

# bcrypt only uses the first 72 bytes; newer versions raise an error instead of
# silently truncating. We truncate explicitly to keep behaviour predictable
# and consistent between hashing and verification.
_BCRYPT_MAX_BYTES = 72
_BCRYPT_ROUNDS = 12


def _bcrypt_safe(plain_password: str) -> str:
    """Return the password truncated to the bcrypt 72-byte limit."""
    encoded = plain_password.encode("utf-8")
    if len(encoded) > _BCRYPT_MAX_BYTES:
        encoded = encoded[:_BCRYPT_MAX_BYTES]
    return encoded.decode("utf-8", errors="ignore")


def hash_password(plain_password: str) -> str:
    """Hash a plain-text password using bcrypt.

    The resulting hash (e.g. $2b$12$...) is verifiable by both this
    FastAPI application and any Laravel application using the default
    bcrypt hasher (password => 'hashed' cast or Hash::make()).
    """
    secret = _bcrypt_safe(plain_password).encode("utf-8")
    return bcrypt.hashpw(secret, bcrypt.gensalt(_BCRYPT_ROUNDS)).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plain-text password against a stored hash.

    Handles:
    - bcrypt hashes ($2b$ or $2y$) — from Laravel or this app
    - Werkzeug PBKDF2 hashes (pbkdf2:sha256:...) — legacy FastAPI hashes
      via a transparent fallback so existing users can still log in.
    """
    # Transparent fallback for legacy Werkzeug PBKDF2 hashes
    if hashed_password.startswith("pbkdf2:"):
        try:
            from werkzeug.security import check_password_hash as _werkzeug_check
            return _werkzeug_check(hashed_password, plain_password)
        except Exception:
            return False

    try:
        return bcrypt.checkpw(_bcrypt_safe(plain_password).encode("utf-8"), hashed_password.encode("utf-8"))
    except (ValueError, TypeError):     # not a bcrypt hash
        return False


def password_strength_check(password: str):
    return (
            len(password) >= 8
            and any(char.isalpha() for char in password)
            and any(char.isdigit() for char in password)
        )
