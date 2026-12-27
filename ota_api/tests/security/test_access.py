"""Who may get into the engine: login tokens, one-time codes, staff pages, and what the request log keeps."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import config
from app.helpers import authentication
from app.helpers.common import get_ota_db_session
from app.helpers.finance import postings
from app.helpers.finance.wallets import WalletError
from app.main import app
from app.middleware.APILogMiddleware import APILogMiddleware
from app.models.otadb.Otp import Otp
from app.models.otadb.User import User
from app.models.otadb.UserToken import UserToken
from app.services import otp as otp_service

PASSWORD = "New-Password-1"


class FakeRedis:
    """Sessions and counters in memory."""

    def __init__(self):
        self.data, self.counts = {}, {}

    def get_data(self, key, db=None):
        return self.data.get(key)

    def set_data_ttl(self, key, value, ttl, db=None):
        self.data[key] = value

    def count_within(self, key, seconds):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    def delete_key(self, key, db=None):
        self.counts.pop(key, None)


class AccessTestCase(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        User.__table__.create(engine)
        Otp.__table__.create(engine)
        with engine.begin() as raw:   # the model has a default SQLite cannot read
            raw.execute(text("CREATE TABLE change_password_logs (id INTEGER PRIMARY KEY, username, password, changed_by, created_at, updated_at)"))
        self.session = sessionmaker(bind=engine)
        self.db = self.session()
        self.redis = FakeRedis()
        for patch in (mock.patch.object(authentication, "get_ota_db_session", lambda: iter([self.session()])),
                      mock.patch.object(authentication, "redis_helper", self.redis),
                      mock.patch.object(otp_service, "counters", self.redis),
                      mock.patch.object(authentication, "remove_tokens"),
                      mock.patch.object(authentication, "_send_otp_email"),
                      mock.patch.object(APILogMiddleware, "async_save_log", mock.AsyncMock())):
            patch.start()
            self.addCleanup(patch.stop)
        app.dependency_overrides[get_ota_db_session] = lambda: self.session()   # never the real database
        self.addCleanup(app.dependency_overrides.clear)
        self.addCleanup(engine.dispose)
        self.addCleanup(self.db.close)

    def user(self, user_id=1, role="client", user_type="Agent", agency_id=7, status="active"):
        self.db.add(User(id=user_id, uuid=f"u{user_id}", username=f"user{user_id}", email=f"u{user_id}@example.com",
                         password="old", users_roles=role, user_type=user_type, agency_id=agency_id,
                         account_status=status))
        self.db.commit()

    def token(self, user_id=1, session=True, **claims):
        payload = {"id": user_id, "username": f"user{user_id}", "device": "desktop", **claims}
        token = jwt.encode(payload, config.JWT_SECRET_KEY, algorithm=config.JWT_ALGORITHM)
        if session:
            self.redis.data[token] = f"user{user_id}"
        return token

    def owner(self, token):
        return asyncio.run(authentication.token_validation(token))


class LoginTokenTest(AccessTestCase):
    def test_a_logged_in_user_is_accepted(self):
        self.user()
        self.assertEqual(self.owner(self.token())["id"], 1)

    def test_a_signed_token_without_a_session_is_refused(self):
        self.user(role="system", user_type="System", agency_id=None)
        token = self.token(session=False)
        self.assertIsNone(self.owner(token))
        answer = TestClient(app).post("/api/v1/finance/postings", json={},
                                      headers={"Authorization": f"Bearer {token}", "tokentype": "sync-token"})
        self.assertEqual(answer.status_code, 401)

    def test_a_switched_off_account_loses_its_token(self):
        self.user(status="inactive")
        self.assertIsNone(self.owner(self.token()))

    def test_the_role_comes_from_the_account_not_the_token(self):
        self.user(role="client")
        self.assertEqual(self.owner(self.token(users_roles="system"))["users_roles"], "client")

    def test_a_person_with_a_role_called_system_is_not_a_system_account(self):
        self.user(role="system", user_type="Staff")
        self.assertIsNone(self.owner(self.token()))

    def test_no_token_is_accepted_when_sessions_cannot_be_read(self):
        self.user()
        token = self.token()
        with mock.patch.object(self.redis, "get_data", side_effect=authentication.RedisError("down")), \
                mock.patch.object(authentication, "write_log"):
            self.assertIsNone(self.owner(token))

    def test_the_engine_refuses_a_missing_short_or_published_secret(self):
        for secret in ("", "short", *config.PUBLISHED_SECRETS):
            with mock.patch.dict("os.environ", JWT_SECRET_KEY=secret), self.assertRaises(RuntimeError):
                config.own_secret("JWT_SECRET_KEY")

    def test_a_two_factor_token_cannot_be_made_from_a_login_token(self):
        made = authentication.encode_info_token({"username": "user1"})
        self.assertEqual(authentication.decode_info_token(made), {"username": "user1"})
        with self.assertRaises(ValueError):
            authentication.decode_info_token(self.token())


class AgencyLoginTest(AccessTestCase):
    """The agent portal: a customer agency's people sign in with their back office role names."""

    def setUp(self):
        super().setUp()
        UserToken.__table__.create(self.db.get_bind())
        self.db.execute(text("CREATE TABLE agencies (id INTEGER PRIMARY KEY, is_house, deleted_at)"))
        self.db.execute(text("INSERT INTO agencies (id, is_house) VALUES (1, 1), (7, 0)"))
        self.db.commit()
        check = mock.patch.object(authentication, "verify_password", lambda given, stored: given == stored)
        check.start()
        self.addCleanup(check.stop)

    def login(self, password="old"):
        return authentication.authenticate_user("user1", password)["status"]

    def test_an_agency_user_signs_in_whatever_the_role_is_called(self):
        self.user(role="Agency Admin")
        self.assertEqual(self.login(), 200)
        self.assertEqual(self.login("wrong"), 401)

    def test_the_email_works_like_the_username(self):
        self.user(role="Agency Admin")
        self.assertEqual(authentication.authenticate_user("U1@Example.com", "old")["user"].username, "user1")
        self.assertEqual(authentication.authenticate_user("u1@example.com", "wrong")["status"], 401)
        self.assertEqual(authentication.authenticate_user("nobody@example.com", "old")["status"], 404)

    def test_our_staff_and_house_agency_staff_do_not(self):
        self.user(role="Operations Manager", agency_id=None)
        self.assertEqual(self.login(), 403)
        self.db.query(User).update({"agency_id": 1})
        self.db.commit()
        self.assertEqual(self.login(), 403)

    def test_a_system_role_on_an_agency_user_is_refused(self):
        self.user(role="system", user_type="Agent")
        self.assertEqual(self.login(), 403)

    def test_the_email_also_ends_older_sessions(self):
        self.user(role="Agency Admin")
        self.db.query(User).update({"logged_in_web": 2, "logged_in_mobile": 0, "total_logged_in": 2, "max_login_web": 2, "total_max_login": 5})
        self.db.commit()
        with mock.patch.object(authentication, "remove_tokens", return_value={"status": True}) as removed:
            answer = TestClient(app).post("/api/v1/auth/remove-session",
                                          data={"username": "U1@example.com", "password": "old", "device": "Desktop"}).json()
        self.assertEqual(answer["status"], 200)
        self.assertEqual(removed.call_args.kwargs["username"], "user1")
        self.db.expire_all()
        self.assertEqual(self.db.query(User).one().logged_in_web, 0)

    def test_signing_out_ends_the_session_and_frees_its_place(self):
        self.user()
        self.db.query(User).update({"logged_in_web": 2, "logged_in_mobile": 0, "total_logged_in": 2})
        token = self.token()
        self.db.add(UserToken(username="user1", user_id=1, token=token, device="Desktop", token_type="session"))
        self.db.commit()
        with mock.patch.object(self.redis, "delete_key", lambda key, db=None: self.redis.data.pop(key, None)):
            for _ in range(2):      # the second time it has ended already
                answer = TestClient(app).post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {token}"}).json()
                self.assertEqual(answer["status"], 200)
        self.assertIsNone(self.owner(token))
        self.db.expire_all()
        self.assertEqual(self.db.query(User).one().logged_in_web, 1)


class ForgottenPasswordTest(AccessTestCase):
    def call(self, path, **body):
        return TestClient(app).post(f"/api/v1/auth/{path}", json={"username": "user1", **body}).json()["status"]

    def ask(self):
        status = self.call("forgot-password")
        self.code = self.db.query(Otp).order_by(Otp.id.desc()).first()
        return status

    def reset(self, otp):
        return self.call("reset-forgot-password", otp=int(otp), password=PASSWORD, confirm_password=PASSWORD)

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(authentication, "validate_password_policy", mock.AsyncMock(return_value=None))
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_right_code_changes_the_password_once(self):
        self.user()
        self.assertEqual(self.ask(), 200)
        self.assertRegex(self.code.otp, r"^\d{6}$")
        otp = self.code.otp
        self.assertEqual(self.call("verify-otp", otp=int(otp), info_token=None), 200)
        self.assertEqual(self.reset(otp), 200)
        self.assertEqual(self.reset(otp), 422)
        self.db.expire_all()
        self.assertNotEqual(self.db.get(User, 1).password, "old")

    def test_someone_else_cannot_use_a_code_the_user_confirmed(self):
        self.user()
        self.ask()
        self.call("verify-otp", otp=int(self.code.otp), info_token=None)
        self.assertEqual(self.reset(111111 if self.code.otp != "111111" else 222222), 422)

    def test_the_right_code_does_not_work_after_five_wrong_ones(self):
        self.user()
        self.ask()
        wrong = 111111 if self.code.otp != "111111" else 222222
        for _ in range(otp_service.MAX_TRIES):
            self.assertEqual(self.call("verify-otp", otp=wrong, info_token=None), 422)
        self.assertEqual(self.call("verify-otp", otp=int(self.code.otp), info_token=None), 422)

    def test_asking_again_does_not_give_a_code_more_time_and_is_limited(self):
        self.user()
        self.ask()
        expires = self.code.expires_at
        for _ in range(otp_service.DAILY_MAX_OTP - 1):
            self.assertEqual(self.ask(), 200)
        self.assertEqual(self.ask(), 422)
        self.assertEqual(self.code.expires_at, expires)
        self.assertEqual(self.db.query(Otp).count(), 1)

    def test_our_staff_and_system_accounts_cannot_reset_here(self):
        self.user(1, role="Super Admin", user_type="Staff", agency_id=None)
        self.assertEqual(self.call("forgot-password"), 404)
        self.user(2, role="system", user_type="System", agency_id=7)
        self.assertEqual(self.call("forgot-password", username="user2"), 404)


class ClosedPagesTest(AccessTestCase):
    def get(self, path, role):
        self.user(role=role, user_type="System" if role == "system" else "Agent")
        return TestClient(app).get(path, headers={"Authorization": f"Bearer {self.token()}"}).status_code

    def test_reports_are_for_engine_staff_only(self):
        self.assertEqual(self.get("/api/v1/reports/booking/1", "client"), 403)

    def test_every_company_page_has_the_staff_guard(self):
        groups = ("reports", "export", "idm", "dashboard", "users", "ip", "permission")
        for route in app.routes:
            if route.path.startswith(tuple(f"/api/v1/{group}/" for group in groups)):
                guards = [getattr(d.call, "__name__", "") for d in route.dependant.dependencies]
                self.assertIn("require_staff", guards, route.path)

    def test_the_open_cache_page_is_gone(self):
        self.assertEqual(self.get("/api/v1/public/clear-cache?key=x", "admin"), 404)

    def test_money_cannot_be_added_without_an_approval_on_a_real_server(self):
        data = {"wallet_id": 1, "amount": 500, "type": "Deposit", "idempotency_key": "k"}
        with mock.patch.object(postings, "APP_ENV", "PROD"), self.assertRaises(WalletError):
            postings.post_event("wallet_movement", data, SimpleNamespace())


class RequestLogTest(unittest.TestCase):
    def setUp(self):
        self.log = APILogMiddleware(app)

    def test_tokens_passwords_and_codes_are_not_saved(self):
        headers = self.log.mask_sensitive_data({"Authorization": "Bearer abc", "cookie": "x", "accept": "json"})
        self.assertEqual(headers, {"Authorization": "****", "cookie": "****", "accept": "json"})
        self.assertNotIn("123456", self.log.mask_sensitive_raw_body('{"otp": 123456}'))
        answer = self.log.mask_answer(json.dumps({"data": {"access_token": "abc", "refresh_token": "def", "pnr": "ABCDEF"}}))
        self.assertEqual(json.loads(answer), {"data": {"access_token": "****", "refresh_token": "****", "pnr": "ABCDEF"}})


class HealthPageTest(unittest.TestCase):
    def test_it_tells_nothing_about_the_server(self):
        answer = TestClient(app).get("/api/v1/system/health")
        self.assertEqual(200, answer.status_code)
        self.assertFalse(answer.json().get("data"))


if __name__ == "__main__":
    unittest.main()
