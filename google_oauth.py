"""Secure Google OAuth helpers for Global AI Studio."""

import os
import json
import time
import secrets
import hashlib
import urllib.parse
import urllib.request
import urllib.error

import jwt
from jwt import PyJWKClient


GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = {
    "https://accounts.google.com",
    "accounts.google.com",
}


class GoogleOAuthError(Exception):
    """Raised when Google OAuth cannot be completed safely."""


def oauth_configured():
    return bool(
        os.environ.get("GOOGLE_CLIENT_ID", "").strip()
        and os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
        and redirect_uri()
    )


def redirect_uri():
    value = os.environ.get("GOOGLE_REDIRECT_URI", "").strip()

    if value:
        return value

    base = os.environ.get("BASE_URL", "").strip().rstrip("/")

    if not base:
        return ""

    return base + "/auth/google/callback"


def create_flow():
    """Create a one-time OAuth state, nonce and PKCE challenge."""

    if not oauth_configured():
        raise GoogleOAuthError("Google Login is not configured.")

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)

    challenge = (
        __import__("base64")
        .urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest()
        )
        .rstrip(b"=")
        .decode("ascii")
    )

    params = {
        "client_id": os.environ["GOOGLE_CLIENT_ID"].strip(),
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }

    url = GOOGLE_AUTH_URL + "?" + urllib.parse.urlencode(params)

    return {
        "url": url,
        "state": state,
        "nonce": nonce,
        "verifier": verifier,
    }


def exchange_code(code, verifier):
    """Exchange an authorization code for Google's token response."""

    if not oauth_configured():
        raise GoogleOAuthError("Google Login is not configured.")

    if not isinstance(code, str) or not code or len(code) > 4096:
        raise GoogleOAuthError("Invalid Google authorization code.")

    if not isinstance(verifier, str) or not verifier or len(verifier) > 256:
        raise GoogleOAuthError("Invalid PKCE verifier.")

    payload = {
        "code": code,
        "client_id": os.environ["GOOGLE_CLIENT_ID"].strip(),
        "client_secret": os.environ["GOOGLE_CLIENT_SECRET"].strip(),
        "redirect_uri": redirect_uri(),
        "grant_type": "authorization_code",
        "code_verifier": verifier,
    }

    request = urllib.request.Request(
        GOOGLE_TOKEN_URL,
        data=urllib.parse.urlencode(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.loads(response.read(65536))

    except (
        urllib.error.URLError,
        urllib.error.HTTPError,
        TimeoutError,
        ValueError,
    ) as exc:
        raise GoogleOAuthError("Google token exchange failed.") from exc

    if not isinstance(data, dict) or not data.get("id_token"):
        raise GoogleOAuthError("Google did not return an ID token.")

    return data


def verify_id_token(id_token, expected_nonce):
    """Verify signature and required Google identity claims."""

    if not isinstance(id_token, str) or not id_token:
        raise GoogleOAuthError("Missing Google ID token.")

    if not isinstance(expected_nonce, str) or not expected_nonce:
        raise GoogleOAuthError("Missing OAuth nonce.")

    client_id = os.environ.get("GOOGLE_CLIENT_ID", "").strip()

    if not client_id:
        raise GoogleOAuthError("Google Login is not configured.")

    try:
        jwks = PyJWKClient(
            GOOGLE_JWKS_URL,
            cache_keys=True,
            timeout=10,
        )

        signing_key = jwks.get_signing_key_from_jwt(id_token)

        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=client_id,
            issuer=list(GOOGLE_ISSUERS),
            options={
                "require": [
                    "exp",
                    "iat",
                    "iss",
                    "aud",
                    "sub",
                    "email",
                ],
            },
            leeway=60,
        )

    except Exception as exc:
        raise GoogleOAuthError("Google identity verification failed.") from exc

    if not secrets.compare_digest(
        str(claims.get("nonce", "")),
        expected_nonce,
    ):
        raise GoogleOAuthError("Google sign-in verification failed.")

    if claims.get("email_verified") is not True:
        raise GoogleOAuthError("Google email is not verified.")

    email = str(claims.get("email", "")).strip().lower()
    subject = str(claims.get("sub", "")).strip()

    if not email or len(email) > 254 or not subject:
        raise GoogleOAuthError("Google account information is incomplete.")

    return {
        "sub": subject,
        "email": email,
        "name": str(claims.get("name", ""))[:200],
    }
