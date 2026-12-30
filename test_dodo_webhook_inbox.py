
import json
import os
import sqlite3
import tempfile
import unittest

import dodo_jobs
import dodo_webhook_inbox


class DodoWebhookInboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "inbox.db")

        def connect():
            con = sqlite3.connect(self.path, timeout=10)
            con.row_factory = sqlite3.Row
            return con

        self.connect = connect
        dodo_jobs.configure(connect, False)
        dodo_jobs.init_schema()
        dodo_webhook_inbox.configure(connect, False)
        dodo_webhook_inbox.init_schema()

        self.event = {
            "type": "subscription.active",
            "data": {"subscription_id": "sub_test_1"},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def rows(self):
        con = self.connect()
        try:
            inbox = con.execute(
                "SELECT * FROM dodo_webhook_inbox"
            ).fetchall()
            jobs = con.execute(
                "SELECT * FROM dodo_jobs"
            ).fetchall()
            return inbox, jobs
        finally:
            con.close()

    def test_new_event_and_job_are_stored_together(self):
        self.assertTrue(
            dodo_webhook_inbox.store_and_enqueue(
                "msg_001", self.event, now=100
            )
        )
        inbox, jobs = self.rows()
        self.assertEqual(len(inbox), 1)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(inbox[0]["status"], "received")
        self.assertEqual(inbox[0]["delivery_id"], "msg_001")
        self.assertEqual(
            jobs[0]["kind"], dodo_webhook_inbox.JOB_KIND
        )
        self.assertEqual(jobs[0]["ref"], "msg_001")
        self.assertEqual(
            json.loads(inbox[0]["payload_json"]), self.event
        )

    def test_duplicate_delivery_is_ignored(self):
        self.assertTrue(
            dodo_webhook_inbox.store_and_enqueue(
                "msg_002", self.event
            )
        )
        self.assertFalse(
            dodo_webhook_inbox.store_and_enqueue(
                "msg_002", self.event
            )
        )
        inbox, jobs = self.rows()
        self.assertEqual(len(inbox), 1)
        self.assertEqual(len(jobs), 1)

    def test_invalid_delivery_id_is_rejected(self):
        for value in ("", "  ", "x" * 256, None):
            with self.subTest(value=value):
                with self.assertRaises(
                    dodo_webhook_inbox.InboxError
                ):
                    dodo_webhook_inbox.store_and_enqueue(
                        value, self.event
                    )

    def test_invalid_event_shape_is_rejected(self):
        invalid_events = (
            {},
            {"type": "bad type", "data": {}},
            {"type": "payment.succeeded", "data": []},
        )
        for event in invalid_events:
            with self.subTest(event=event):
                with self.assertRaises(
                    dodo_webhook_inbox.InboxError
                ):
                    dodo_webhook_inbox.store_and_enqueue(
                        "msg_bad", event
                    )

    def test_enqueue_failure_rolls_back_inbox_row(self):
        original = dodo_jobs.enqueue

        def fail(*args, **kwargs):
            raise RuntimeError("simulated enqueue failure")

        dodo_jobs.enqueue = fail
        try:
            with self.assertRaises(RuntimeError):
                dodo_webhook_inbox.store_and_enqueue(
                    "msg_rollback", self.event
                )
        finally:
            dodo_jobs.enqueue = original

        inbox, jobs = self.rows()
        self.assertEqual(inbox, [])
        self.assertEqual(jobs, [])

    def test_status_update_only_accepts_known_states(self):
        dodo_webhook_inbox.store_and_enqueue(
            "msg_003", self.event
        )

        con = self.connect()
        try:
            cur = con.cursor()
            self.assertTrue(
                dodo_webhook_inbox.update_status(
                    cur, "msg_003", "processed", now=200
                )
            )
            con.commit()
        finally:
            con.close()

        inbox, _ = self.rows()
        self.assertEqual(inbox[0]["status"], "processed")
        self.assertEqual(inbox[0]["processed_at"], 200)

        con = self.connect()
        try:
            with self.assertRaises(
                dodo_webhook_inbox.InboxError
            ):
                dodo_webhook_inbox.update_status(
                    con.cursor(), "msg_003", "done"
                )
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
