"""
app/helpers/agency/account.py

What the signed-in user may change about themselves: name, phone, password and the look of the portal. The email stays with our team,
because the sign-in codes go there.
"""

import asyncio

from app.helpers.finance.store import finance_transaction
from app.helpers.flight.access import Caller
from app.helpers.password_policy import validate_password_policy
from app.utils.password_utils import hash_password, verify_password
from app.utils.redis_utils import RedisHelper

MAX_TRIES = 5
TRIES_WINDOW_SECONDS = 15 * 60

counters = RedisHelper()


def update(caller: Caller, name: str, phone: str) -> None:
    with finance_transaction() as store:
        user = int(caller.user_id)
        if store.row("SELECT id FROM users WHERE phone = :phone AND id <> :id", phone=phone, id=user):
            raise ValueError("Another account already uses this phone number.")
        store.execute("UPDATE users SET name = :name, phone = :phone, updated_at = :now WHERE id = :id",
                      name=name, phone=phone, now=store.now(), id=user)


def choose_theme(caller: Caller, theme: str) -> None:
    """The portal knows which themes exist; here it is only kept with the user."""
    with finance_transaction() as store:
        store.execute("UPDATE users SET portal_theme = :theme WHERE id = :id", theme=theme, id=int(caller.user_id))


def change_password(caller: Caller, current: str, new: str, token: str) -> None:
    """Every other sign in of this user ends; the one with `token` stays."""
    tries = f"password-tries:{caller.user_id}"
    if counters.count_within(tries, TRIES_WINDOW_SECONDS) > MAX_TRIES:
        raise ValueError("Too many tries. Please wait 15 minutes and try again.")

    with finance_transaction() as store:
        user = store.row("SELECT id, username, password FROM users WHERE id = :id", id=int(caller.user_id))
        if not verify_password(current, user["password"]):
            raise ValueError("Your current password is not right.")
        if current == new:
            raise ValueError("Choose a password you are not using now.")
        weakness = asyncio.run(validate_password_policy(new))
        if weakness:
            raise ValueError(weakness)

        _end_other_sign_ins(user["username"], token)
        hashed, now = hash_password(new), store.now()
        store.execute("UPDATE users SET password = :password, first_login = 0, logged_in_web = 1, logged_in_mobile = 0, "
                      "total_logged_in = 1, updated_at = :now WHERE id = :id", password=hashed, now=now, id=user["id"])
        store.execute("INSERT INTO change_password_logs (username, password, changed_by, created_at, updated_at) "
                      "VALUES (:username, :password, :username, :now, :now)", username=user["username"], password=hashed, now=now)
    counters.delete_key(tries)


def _end_other_sign_ins(username: str, token: str) -> None:
    from app.helpers.authentication import remove_tokens_except_current

    if not remove_tokens_except_current(username, "all", token)["status"]:
        raise RuntimeError("The other sign ins could not be ended")
