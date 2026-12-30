
"""Dodo Payments webhook signature verification helpers."""

import base64
import hashlib
import hmac
import json
import os
import time


DEFAULT_TOLERANCE_SECONDS = 300


class WebhookVerificationError(ValueError):
    """Raised when a Dodo webhook cannot be safely verified."""


def verify_webhook(raw_body, headers, secret=None, now=None,
                   tolerance=DEFAULT_TOLERANCE_SECONDS):
    """Verify Standard Webhooks signature before parsing the JSON payload.

    raw_body must be the exact bytes received over HTTP.
    """
    if not isinstance(raw_body, bytes):
        raise WebhookVerificationError("raw_body_must_be_bytes")

    if not raw_body or len(raw_body) > 1024 * 1024:
        raise WebhookVerificationError("invalid_body_size")

    normalized = {
        str(key).lower(): str(value)
        for key, value in headers.items()
    }

    webhook_id = normalized.get("webhook-id", "").strip()
    timestamp = normalized.get("webhook-timestamp", "").strip()
    signatures = normalized.get("webhook-signature", "").strip()

    if not webhook_id or not timestamp or not signatures:
        raise WebhookVerificationError("missing_signature_headers")

    if len(webhook_id) > 255:
        raise WebhookVerificationError("invalid_webhook_id")

    try:
        timestamp_number = int(timestamp)
    except (TypeError, ValueError):
        raise WebhookVerificationError("invalid_timestamp")

    current_time = int(time.time() if now is None else now)

    if abs(current_time - timestamp_number) > tolerance:
        raise WebhookVerificationError("timestamp_out_of_range")

    secret = secret or os.environ.get("DODO_PAYMENTS_WEBHOOK_KEY", "")

    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise WebhookVerificationError("invalid_webhook_secret")

    try:
        key = base64.b64decode(secret[6:], validate=True)
    except (ValueError, TypeError):
        raise WebhookVerificationError("invalid_webhook_secret")

    if not key:
        raise WebhookVerificationError("invalid_webhook_secret")

    signed_content = (
        webhook_id.encode("utf-8")
        + b"."
        + timestamp.encode("ascii")
        + b"."
        + raw_body
    )

    expected = base64.b64encode(
        hmac.new(key, signed_content, hashlib.sha256).digest()
    ).decode("ascii")

    verified = False

    for item in signatures.split():
        parts = item.split(",", 1)
        if len(parts) == 2 and parts[0] == "v1":
            if hmac.compare_digest(parts[1], expected):
                verified = True
                break

    if not verified:
        raise WebhookVerificationError("invalid_signature")

    try:
        event = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise WebhookVerificationError("invalid_json")

    if not isinstance(event, dict):
        raise WebhookVerificationError("invalid_event")

    return event
