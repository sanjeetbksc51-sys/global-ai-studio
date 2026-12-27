"""SQLite tests. Temporary files only; never touches a real database."""
import os, sqlite3, tempfile, unittest
from datetime import datetime, timedelta, timezone

import membership_block as m

DAY = timedelta(days=1)


class MembershipTests(unittest.TestCase):
    id_type, a, b = "INTEGER", 1, 2

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        path = os.path.join(self.dir.name, "t.db")
        conn = sqlite3.connect(path)
        conn.execute(f"CREATE TABLE users (id {self.id_type} PRIMARY KEY)")
        conn.executemany("INSERT INTO users VALUES (?)", [(self.a,), (self.b,)])
        conn.commit()
        conn.close()
        self.used = 0
        m.configure_membership(lambda: sqlite3.connect(path), False,
                               lambda *args: self.used)
        m.init_membership_schema()
        m.init_membership_schema()  # safe to run twice
        self.now = datetime.now(timezone.utc)

    def tearDown(self):
        self.dir.cleanup()

    def pro(self):
        m.activate_pro_membership(self.a, self.now - DAY, self.now + 30 * DAY)

    def test_default_free(self):
        self.assertIsNone(m.get_membership(self.a))
        self.assertEqual(m.get_user_quota(self.a)["limit"], 10)

    def test_pro_only_for_that_user(self):
        self.pro()
        self.assertEqual(m.get_user_quota(self.a)["limit"], 100)
        self.assertEqual(m.get_user_plan(self.b), "free")

    def test_one_row_per_user(self):
        self.pro()
        first = m.get_membership(self.a)["id"]
        self.pro()
        self.assertEqual(m.get_membership(self.a)["id"], first)

    def test_cancelled_stays_until_expiry(self):
        self.pro()
        self.assertTrue(m.cancel_membership(self.a))
        self.assertEqual(m.get_user_plan(self.a), "pro")
        self.assertEqual(m.get_user_plan(self.a, self.now + 31 * DAY), "free")

    def test_expired_and_revoked_are_free(self):
        for end in (m.expire_membership, m.revoke_membership):
            self.pro()
            self.assertTrue(end(self.a))
            self.assertEqual(m.get_user_plan(self.a), "free")

    def test_downgrade_then_next_month(self):
        self.pro()
        m.expire_membership(self.a)
        self.used = 40
        self.assertEqual(m.get_user_quota(self.a)["remaining"], 0)
        self.used = 0  # new month has no usage
        later = m.get_user_quota(self.a, self.now + 40 * DAY)
        self.assertEqual(later["remaining"], 10)

    def test_utc_month_boundary(self):
        q = m.get_user_quota(self.a, datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc))
        self.assertTrue(q["resets_at"].startswith("2027-01-01"))

    def test_bad_input(self):
        naive = datetime(2030, 1, 1)
        for args in ((self.a, naive, naive + DAY),
                     (self.a, self.now, self.now - DAY),
                     (999999 if self.id_type == "INTEGER" else "nobody",
                      self.now, self.now + DAY)):
            with self.assertRaises(ValueError):
                m.activate_pro_membership(*args)
        with self.assertRaises(ValueError):
            m.get_membership(None)


class TextIdTests(MembershipTests):
    id_type, a, b = "TEXT", "user-a", "user-b"


if __name__ == "__main__":
    unittest.main()
