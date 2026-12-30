
import base64
import hashlib
import hmac
import json
import unittest

import dodo_webhooks


class DodoWebhookVerificationTests(unittest.TestCase):

    def setUp(self):
        self.key = b"test-webhook-secret-for-local-tests"
        self.secret = "whsec_" + base64.b64encode(self.key).decode()
        self.body = json.dumps({
            "id": "evt_test_123",
            "type": "test.event"
        }).encode()
        self.webhook_id = "msg_test_123"
        self.timestamp = "1800000000"

        signed = (
            self.webhook_id.encode()
            + b"."
            + self.timestamp.encode()
            + b"."
            + self.body
        )

        signature = base64.b64encode(
            hmac.new(self.key, signed, hashlib.sha256).digest()
        ).decode()

        self.headers = {
            "webhook-id": self.webhook_id,
            "webhook-timestamp": self.timestamp,
            "webhook-signature": "v1," + signature,
        }

    def verify(self, headers=None, body=None, now=1800000000):
        return dodo_webhooks.verify_webhook(
            self.body if body is None else body,
            self.headers if headers is None else headers,
            secret=self.secret,
            now=now,
        )

    def test_valid_signature_is_accepted(self):
        event = self.verify()
        self.assertEqual(event["id"], "evt_test_123")

    def test_invalid_signature_is_rejected(self):
        headers = dict(self.headers)
        headers["webhook-signature"] = "v1,invalid"
        with self.assertRaises(dodo_webhooks.WebhookVerificationError):
            self.verify(headers=headers)

    def test_missing_headers_are_rejected(self):
        with self.assertRaises(dodo_webhooks.WebhookVerificationError):
            self.verify(headers={})

    def test_old_timestamp_is_rejected(self):
        with self.assertRaises(dodo_webhooks.WebhookVerificationError):
            self.verify(now=1800001000)

    def test_modified_body_is_rejected(self):
        with self.assertRaises(dodo_webhooks.WebhookVerificationError):
            self.verify(body=self.body + b" ")

    def test_invalid_json_is_rejected(self):
        signed = (
            self.webhook_id.encode()
            + b"."
            + self.timestamp.encode()
            + b"."
            + b"not-json"
        )
        signature = base64.b64encode(
            hmac.new(self.key, signed, hashlib.sha256).digest()
        ).decode()
        headers = dict(self.headers)
        headers["webhook-signature"] = "v1," + signature

        with self.assertRaises(dodo_webhooks.WebhookVerificationError):
            self.verify(headers=headers, body=b"not-json")

    def test_invalid_secret_is_rejected(self):
        with self.assertRaises(dodo_webhooks.WebhookVerificationError):
            dodo_webhooks.verify_webhook(
                self.body, self.headers,
                secret="wrong-secret", now=1800000000
            )


if __name__ == "__main__":
    unittest.main()
