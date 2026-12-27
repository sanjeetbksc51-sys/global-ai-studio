"""SQLite tests. Temporary files only."""
import datetime as dt
import os
import sqlite3
import tempfile
import threading
import unittest

import membership_block as mb
import quota

UTC = dt.timezone.utc
DAY = dt.timedelta(days=1)


def count(cur, user_id, start, end):
    cur.execute(mb._q("SELECT COUNT(*) AS n FROM test_generations WHERE user_id = ? "
                      "AND created_at >= ? AND created_at < ?"),
                (user_id, int(start.timestamp()), int(end.timestamp())))
    return mb._row(cur)["n"]


def save(cur, user_id, result):
    cur.execute(mb._q("INSERT INTO test_generations VALUES (?, ?, ?)"),
                (user_id, result, int(dt.datetime.now(UTC).timestamp())))


class QuotaTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "q.db")
        self.sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
        self.sql("CREATE TABLE test_generations (user_id INTEGER, result TEXT, created_at INTEGER)")
        self.sql("INSERT INTO users VALUES (1), (2)")
        quota.configure_quota(lambda: sqlite3.connect(self.path, timeout=30), False, count)
        quota.init_quota_schema()
        self.now = dt.datetime.now(UTC)

    def tearDown(self):
        self.dir.cleanup()

    def sql(self, query, args=()):
        conn = sqlite3.connect(self.path)
        rows = conn.execute(query, args).fetchall()
        conn.commit()
        conn.close()
        return rows

    def use(self, n, user=1):
        for _ in range(n):
            self.sql("INSERT INTO test_generations VALUES (?, 'x', ?)",
                     (user, int(self.now.timestamp())))

    def saved(self):
        return self.sql("SELECT COUNT(*) FROM test_generations")[0][0]

    def pending(self):
        return self.sql("SELECT COUNT(*) FROM quota_reservations")[0][0]

    def pro(self):
        mb.activate_pro_membership(1, self.now - DAY, self.now + 30 * DAY)

    def test_free_limit(self):
        self.use(9)
        quota.run_with_quota(1, lambda: "ok", save)
        with self.assertRaises(quota.QuotaExceeded):
            quota.reserve(1)
        self.assertEqual((self.saved(), self.pending()), (10, 0))

    def test_pro_limit_and_downgrade(self):
        self.pro()
        self.use(99)
        quota.run_with_quota(1, lambda: "ok", save)
        with self.assertRaises(quota.QuotaExceeded):
            quota.reserve(1)
        mb.expire_membership(1)
        self.assertEqual(mb.get_user_quota(1)["remaining"], 0)

    def test_plan_rule_matches_part_1(self):
        self.pro()
        mb.cancel_membership(1)
        self.use(10)
        quota.reserve(1)  # cancelled is still Pro
        mb.revoke_membership(1)
        with self.assertRaises(quota.QuotaExceeded):
            quota.reserve(1)

    def test_failure_releases(self):
        def fail():
            raise RuntimeError("Gemini failed")
        with self.assertRaises(RuntimeError):
            quota.run_with_quota(1, fail, save)
        self.assertEqual((self.saved(), self.pending()), (0, 0))

    def test_save_failure_rolls_back(self):
        def bad_save(cur, user_id, result):
            save(cur, user_id, result)
            raise RuntimeError("disk error")
        with self.assertRaises(RuntimeError):
            quota.run_with_quota(1, lambda: "ok", bad_save)
        self.assertEqual((self.saved(), self.pending()), (0, 0))

    def test_no_lock_during_generation(self):
        def generate():
            conn = sqlite3.connect(self.path, timeout=0)
            conn.execute("BEGIN IMMEDIATE")  # fails if a lock is held
            conn.rollback()
            conn.close()
            return "ok"
        quota.run_with_quota(1, generate, save)
        self.assertEqual(self.saved(), 1)

    def test_parallel_requests_cannot_pass_limit(self):
        self.use(9)
        results, gate = [], threading.Barrier(20)

        def worker():
            gate.wait()
            try:
                quota.reserve(1)
                results.append("ok")
            except quota.QuotaExceeded:
                results.append("full")

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((results.count("ok"), results.count("full")), (1, 19))

    def test_crashed_reservation_is_ignored(self):
        self.use(9)
        old = quota.reserve(1, self.now - dt.timedelta(seconds=quota.RESERVATION_TTL + 5))
        quota.reserve(1)
        with self.assertRaises(quota.ReservationExpired):
            quota.complete(1, old, "late", save)
        self.assertEqual(self.saved(), 9)

    def test_complete_only_once_and_only_owner(self):
        rid = quota.reserve(1)
        with self.assertRaises(quota.ReservationExpired):
            quota.complete(2, rid, "x", save)
        quota.release(2, rid)
        self.assertEqual(self.pending(), 1)
        quota.complete(1, rid, "x", save)
        with self.assertRaises(quota.ReservationExpired):
            quota.complete(1, rid, "x", save)
        self.assertEqual(self.saved(), 1)

    def test_next_month_resets_and_history_stays(self):
        self.use(10)
        quota.reserve(1, self.now + 40 * DAY)
        self.assertEqual(self.saved(), 10)

    def test_unknown_user(self):
        with self.assertRaises(ValueError):
            quota.reserve(999)


if __name__ == "__main__":
    unittest.main()
