"""An agency manages its own people: never another agency's, never more rights than its admin has, never itself out."""
from unittest import mock

from app.helpers.agency import team
from app.helpers.finance.store import Store
from app.helpers.flight.access import USER_MODEL_TYPE
from app.controllers.v1.AgencyController import NewColleague
from tests.agency.test_portal import PortalTestCase

TABLES = """
DROP TABLE users; DROP TABLE roles;
CREATE TABLE users (id INTEGER PRIMARY KEY, uuid TEXT, user_id TEXT, agency_id INTEGER, name TEXT, username TEXT, email TEXT, phone TEXT,
  password TEXT, user_type TEXT, status TEXT, account_status TEXT DEFAULT 'active', first_login INTEGER, max_login_web INTEGER,
  total_max_login INTEGER, logged_in_web INTEGER, logged_in_mobile INTEGER, total_logged_in INTEGER, last_login TEXT,
  created_by INTEGER, updated_by INTEGER, created_at TEXT, updated_at TEXT, deleted_at TEXT);
CREATE TABLE roles (id INTEGER PRIMARY KEY, name TEXT, scope TEXT);
CREATE TABLE role_has_permissions (permission_id INTEGER, role_id INTEGER);
CREATE TABLE model_has_permissions (permission_id INTEGER, model_type TEXT, model_id INTEGER);
ALTER TABLE agencies ADD COLUMN custom_max_users INTEGER;
ALTER TABLE agency_tiers ADD COLUMN default_max_users INTEGER DEFAULT 10;
INSERT INTO roles VALUES (1, 'Super Admin', 'system'), (6, 'Agency Admin', 'agency'), (7, 'Agency Staff', 'agency'), (8, 'Agency Owner', 'agency');
INSERT INTO role_has_permissions VALUES (1, 1), (1, 6), (2, 6), (3, 6), (1, 7), (1, 8), (2, 8), (3, 8), (4, 8);
"""
ADMIN, STAFF, OWNER = 6, 7, 8


class TeamTest(PortalTestCase):
    def setUp(self):
        super().setUp()
        raw = self.engine.raw_connection()
        raw.executescript(TABLES)
        raw.close()
        tier = self.insert("agency_tiers", name="Standard", default_max_users=10)
        self.execute("UPDATE agencies SET agency_tier_id = :tier", tier=tier)
        self.person(9, self.global_travel, ADMIN)
        self.person(10, self.global_travel, STAFF)
        self.person(11, self.global_travel, OWNER)
        self.person(12, self.other, STAFF)
        self.person(13, self.sub_agent, STAFF)
        self.counters = mock.Mock()
        self.counters.count_within.return_value = 1
        self.signed_out = mock.Mock()
        for name, value in (("counters", self.counters), ("_end_sign_ins", self.signed_out)):
            patch = mock.patch.object(team, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def person(self, user_id, agency, role):
        self.insert("users", id=user_id, agency_id=agency, name=f"User {user_id}", username=f"user{user_id}", email=f"u{user_id}@a.test",
                    phone=f"017000000{user_id}", status="Active", account_status="active")
        self.insert("model_has_roles", role_id=role, model_type=USER_MODEL_TYPE, model_id=user_id)

    def new(self, **changes):
        return {"name": "Karim", "username": "karim", "email": "karim@a.test", "phone": "01711111111", "role_id": STAFF, **changes}

    def user(self, user_id):
        return self.query("SELECT * FROM users WHERE id = :id", id=user_id)[0]

    def role_ids(self, user_id):
        return [r["role_id"] for r in self.query("SELECT role_id FROM model_has_roles WHERE model_id = :id", id=user_id)]

    def test_it_lists_only_this_agencys_people_and_the_roles_it_may_give(self):
        shown = team.members(self.me)
        self.assertEqual({9: False, 10: True, 11: False}, {m["id"]: m["can_change"] for m in shown["members"]})
        self.assertEqual(["Agency Admin", "Agency Staff"], [r["name"] for r in shown["roles"]])
        self.assertNotIn("password", shown["members"][0])
        self.assertEqual({9: ["Agency Admin"], 10: ["Agency Staff"], 11: ["Agency Owner"]},
                         {m["id"]: [r["name"] for r in m["roles"]] for m in shown["members"]})

    def test_more_people_do_not_mean_more_queries(self):
        few = self.reads()
        for user_id in range(20, 30):
            self.person(user_id, self.global_travel, STAFF)
        self.assertEqual(few, self.reads())

    def reads(self):
        with mock.patch.object(Store, "rows", autospec=True, side_effect=Store.rows) as rows:
            team.members(self.me)
        return rows.call_count

    def test_a_new_user_can_sign_in_after_setting_a_password(self):
        added = team.add(self.me, self.new())
        saved = self.user(added["id"])
        self.assertEqual((self.global_travel, "Agent", "active", 3, 9),
                         tuple(saved[k] for k in ("agency_id", "user_type", "account_status", "max_login_web", "created_by")))
        self.assertTrue(saved["password"].startswith("$2"))
        self.assertNotIn("password", added)
        self.assertEqual([STAFF], self.role_ids(added["id"]))
        self.assertEqual(1, len(self.query("SELECT id FROM activity_log WHERE subject_id = :id AND causer_id = 9", id=added["id"])))

    def test_it_refuses_a_taken_name_or_number_in_any_form(self):
        for change in ({"username": "user12"}, {"email": "u12@a.test"}, {"phone": "+88017000000" + "12"}):
            with self.assertRaisesRegex(ValueError, "Another account"):
                team.add(self.me, self.new(**change))

    def test_nobody_gives_more_rights_than_they_have(self):
        for role in (OWNER, 1, 99):
            with self.assertRaises(PermissionError):
                team.add(self.me, self.new(role_id=role))
            with self.assertRaises(PermissionError):
                team.update(self.me, 10, "Rahim", "01722222222", role)
        self.assertEqual([STAFF], self.role_ids(10))

    def test_others_people_and_stronger_people_are_out_of_reach(self):
        for user_id in (11, 12, 13, 99):
            with self.assertRaises(PermissionError):
                team.switch(self.me, user_id, False)
            with self.assertRaises(PermissionError):
                team.update(self.me, user_id, "Rahim", "01722222222", STAFF)
        self.assertEqual({"active"}, {self.user(i)["account_status"] for i in (11, 12, 13)})

    def test_nobody_changes_themselves(self):
        with self.assertRaises(ValueError):
            team.switch(self.me, 9, False)
        with self.assertRaises(ValueError):
            team.update(self.me, 9, "Me", "01722222222", STAFF)

    def test_details_and_role_change(self):
        team.update(self.me, 10, "Rahim", "01722222222", ADMIN)
        self.assertEqual(("Rahim", "01722222222"), (self.user(10)["name"], self.user(10)["phone"]))
        self.assertEqual([ADMIN], self.role_ids(10))

    def test_switched_off_means_signed_out_until_switched_on(self):
        team.switch(self.me, 10, False)
        self.assertEqual(("Inactive", "off_by_agency"), (self.user(10)["status"], self.user(10)["account_status"]))
        self.signed_out.assert_called_once_with("user10")
        team.switch(self.me, 10, True)
        self.assertEqual("active", self.user(10)["account_status"])

    def test_an_account_our_team_stopped_stays_stopped(self):
        self.execute("UPDATE users SET status = 'Inactive', account_status = 'inactive' WHERE id = 10")
        self.assertFalse(next(m for m in team.members(self.me)["members"] if m["id"] == 10)["can_change"])
        with self.assertRaisesRegex(ValueError, "Our team"):
            team.switch(self.me, 10, True)

    def test_someone_just_switched_off_changes_nothing(self):
        self.execute("UPDATE users SET account_status = 'inactive' WHERE id = 9")
        with self.assertRaises(PermissionError):
            team.switch(self.me, 10, False)

    def test_the_tier_limits_the_number_of_users(self):
        self.execute("UPDATE agency_tiers SET default_max_users = 4")
        team.switch(self.me, team.add(self.me, self.new())["id"], False)
        with self.assertRaisesRegex(ValueError, "limit is 4"):
            team.add(self.me, self.new(username="salma", email="s@a.test", phone="01733333333"))

    def test_the_agencys_own_limit_goes_before_its_tiers(self):
        self.execute("UPDATE agencies SET custom_max_users = 3")
        with self.assertRaisesRegex(ValueError, "limit is 3"):
            team.add(self.me, self.new())
        self.execute("UPDATE agencies SET custom_max_users = 4")
        team.add(self.me, self.new())

    def test_deleted_users_leave_room(self):
        self.execute("UPDATE agencies SET custom_max_users = 3")
        self.execute("UPDATE users SET deleted_at = '2026-12-01' WHERE id = 10")
        team.add(self.me, self.new())

    def test_there_is_a_daily_limit(self):
        self.counters.count_within.return_value = team.MAX_NEW_PER_DAY + 1
        with self.assertRaisesRegex(ValueError, "a day"):
            team.add(self.me, self.new())

    def test_the_invitation_carries_no_password_and_no_html_of_theirs(self):
        with mock.patch.object(team, "MailFunctions") as mail, mock.patch.object(team, "IS_EMAIL_ENABLED", 1), \
                mock.patch.object(team, "AGENT_PORTAL_URL", "https://portal.test/"):
            team.invite({**self.new(), "name": "<a href=x>Win</a>"})
        sent = mail.call_args.kwargs
        self.assertEqual("https://portal.test/forgot-password", sent["button"]["link"])
        self.assertIn("karim", sent["body"])
        self.assertNotIn("<a", sent["userInfo"].name)

    def test_odd_input_is_refused(self):
        NewColleague(**self.new())
        for change in ({"name": "<b>x</b>"}, {"username": "Ka rim"}, {"email": "a@b.test\n"}, {"phone": "call me"}):
            with self.assertRaises(ValueError):
                NewColleague(**self.new(**change))
