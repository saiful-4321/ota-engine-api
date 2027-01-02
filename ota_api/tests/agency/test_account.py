"""A portal user changes their own name, phone and password; the back office's switch decides on sign-in codes."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from pydantic import ValidationError

from app.controllers.v1.AgencyController import ThemeChoice
from app.helpers import password_policy
from app.helpers.agency import account, contact, notices, profile, selling_price
from app.utils.password_utils import hash_password, verify_password
from tests.agency.test_portal import PortalTestCase

USERS = """
DROP TABLE users;
CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, username TEXT, phone TEXT, password TEXT, first_login INTEGER,
  logged_in_web INTEGER, logged_in_mobile INTEGER, total_logged_in INTEGER, updated_at TEXT, portal_theme TEXT,
  email TEXT, is_2fa_enabled INTEGER DEFAULT 0);
CREATE TABLE media (id INTEGER PRIMARY KEY, model_type TEXT, model_id INTEGER, collection_name TEXT, disk TEXT, custom_properties TEXT, deleted_at TEXT);
CREATE TABLE change_password_logs (id INTEGER PRIMARY KEY, username TEXT, password TEXT, changed_by TEXT, created_at TEXT, updated_at TEXT);
"""


class AccountTest(PortalTestCase):
    def setUp(self):
        super().setUp()
        raw = self.engine.raw_connection()
        raw.executescript(USERS)
        raw.close()
        self.insert("users", id=9, name="Karim", username="karim", phone="01700000009", password=hash_password("Old@12345"), first_login=1)
        self.insert("users", id=10, name="Rahim", username="rahim", phone="01700000010", password="x")
        self.counters = mock.Mock()
        self.counters.count_within.return_value = 1
        self.end_others = mock.Mock()
        for target, name, value in ((account, "counters", self.counters), (account, "_end_other_sign_ins", self.end_others),
                                    (account, "validate_password_policy", mock.AsyncMock(return_value=""))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def user(self, user_id=9):
        return self.query("SELECT * FROM users WHERE id = :id", id=user_id)[0]

    def test_name_and_phone_are_saved_for_this_user_only(self):
        account.update(self.me, "Karim Ahmed", "01711111111")
        self.assertEqual(("Karim Ahmed", "01711111111"), (self.user()["name"], self.user()["phone"]))
        self.assertEqual("Rahim", self.user(10)["name"])

    def test_a_phone_of_another_account_is_refused(self):
        with self.assertRaisesRegex(ValueError, "already uses"):
            account.update(self.me, "Karim", "01700000010")

    def test_the_chosen_theme_is_kept_for_this_user_only(self):
        account.choose_theme(self.me, "glass.dark")
        self.assertEqual("glass.dark", self.user()["portal_theme"])
        self.assertIsNone(self.user(10)["portal_theme"])

    def test_the_profile_tells_the_portal_which_theme_was_chosen(self):
        with mock.patch.object(profile, "_wallet"), mock.patch.object(notices, "unread"), mock.patch.object(contact, "our_team"), \
                mock.patch.object(selling_price, "of_agency"), mock.patch.object(profile.Store, "row", autospec=True, side_effect=self.row_of_user_or_agency):
            self.assertIsNone(profile.profile(self.me)["user"]["portal_theme"])
            account.choose_theme(self.me, "glass.dark")
            self.assertEqual("glass.dark", profile.profile(self.me)["user"]["portal_theme"])

    def test_the_logo_is_the_newest_one_of_this_agency_that_is_not_deleted(self):
        def logo(**values):
            self.insert("media", **{"model_type": profile.AGENCY_MODEL, "model_id": self.me.agency_id, "collection_name": "logo",
                                    "disk": "public", **values})

        with profile.finance_transaction() as store:
            self.assertIsNone(profile._logo(store, self.me.agency_id))
        logo(custom_properties='{"stored_path": "uploads/agencies/a/logo/old.webp"}')
        logo(custom_properties='{"stored_path": "uploads/agencies/a/logo/new.webp"}')
        logo(custom_properties='{"stored_path": "uploads/agencies/a/logo/gone.webp"}', deleted_at="2027-01-01")
        logo(custom_properties='{"stored_path": "uploads/agencies/b/logo/other.webp"}', model_id=999)
        logo(custom_properties='{"stored_path": "uploads/users/1/logo/user.webp"}', model_type="App\\Models\\User")
        with profile.finance_transaction() as store:
            self.assertEqual("/storage/uploads/agencies/a/logo/new.webp", profile._logo(store, self.me.agency_id))

    def row_of_user_or_agency(self, store, sql, **values):
        """The test database has no cities and countries."""
        if "FROM agencies" in sql:
            return {f"can_self_{job}": 0 for job in profile.JOBS}
        return self.query(sql, **values)[0]

    def test_a_theme_that_is_not_a_name_a_mode_and_maybe_a_photo_is_refused(self):
        for bad in ("", "glass", "Glass.dark", "glass.dark\n", "glass.dark.beach.x", "<b>.dark", "../x.dark", "a" * 40 + ".dark"):
            with self.subTest(bad), self.assertRaises(ValidationError):
                ThemeChoice(theme=bad)
        for good in ("globe-2.dark", "glass.dark.beach"):
            self.assertEqual(good, ThemeChoice(theme=good).theme)

    def test_the_password_changes_and_other_sign_ins_end(self):
        account.change_password(self.me, "Old@12345", "New@12345", "token-1")
        self.assertTrue(verify_password("New@12345", self.user()["password"]))
        self.assertEqual(0, self.user()["first_login"])
        self.end_others.assert_called_once_with("karim", "token-1")
        self.assertEqual("karim", self.query("SELECT * FROM change_password_logs")[0]["changed_by"])

    def test_nothing_changes_when_it_is_refused(self):
        before = self.user()["password"]
        for current, new, tries in (("Wrong@123", "New@12345", 1), ("Old@12345", "Old@12345", 1), ("Old@12345", "New@12345", 6)):
            self.counters.count_within.return_value = tries
            with self.assertRaises(ValueError):
                account.change_password(self.me, current, new, "token-1")
        self.end_others.side_effect = RuntimeError("redis is down")
        self.counters.count_within.return_value = 1
        with self.assertRaises(RuntimeError):
            account.change_password(self.me, "Old@12345", "New@12345", "token-1")
        self.assertEqual(before, self.user()["password"])


class SignInCodeTest(unittest.TestCase):
    def settings(self, switched_on, channel):
        with mock.patch.object(password_policy, "_otp_channel", return_value=channel):
            return asyncio.run(password_policy.two_factor_policy_settings(SimpleNamespace(is_2fa_enabled=switched_on)))

    def test_the_switch_on_the_user_decides(self):
        self.assertEqual({"two_factor_auth_enabled": True, "otp_sending_option": "email"}, self.settings(1, None))
        self.assertEqual("both", self.settings(1, "both")["otp_sending_option"])
        self.assertFalse(self.settings(0, "email")["two_factor_auth_enabled"])

    def test_the_code_is_still_asked_for_when_the_policy_cannot_be_read(self):
        with mock.patch.object(password_policy, "get_ota_db_session", side_effect=RuntimeError("no database")), \
                mock.patch.object(password_policy, "write_log"):
            self.assertTrue(asyncio.run(password_policy.two_factor_policy_settings(SimpleNamespace(is_2fa_enabled=1)))["two_factor_auth_enabled"])


if __name__ == "__main__":
    unittest.main()
