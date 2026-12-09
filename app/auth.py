"""Sterling Trade Bot — single-user access gate.

NOTE: the gate is currently DISABLED (see ``AUTH_ENABLED`` below) — the
terminal is publicly accessible. This module is kept intact so the gate
can be restored by flipping that one flag.

This is Samuel's personal tool: exactly one login, no registration, no
other users. Credentials come from the environment:

- ``TRADEBOT_USERNAME``
- ``TRADEBOT_PASSWORD``

Both must be set for the gate to be ON. When either is absent the gate is
OFF — that is the local-development mode only; on Render both are set.

Passwords are never compared in plain form: both sides are SHA-256 hashed
and compared with ``hmac.compare_digest`` (constant time). Sessions are
stateless HMAC-signed cookies whose signing key is derived from the
credentials themselves, so changing the password invalidates every
existing session.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time

USERNAME = os.environ.get("TRADEBOT_USERNAME", "")
PASSWORD = os.environ.get("TRADEBOT_PASSWORD", "")

# Disabled 2026-12-09 on Samuel's instruction — set True to restore the gate.
# While False, GATE_ON is False regardless of the credentials in the
# environment: every endpoint serves without a session and /api/login is
# not required by anything.
AUTH_ENABLED = False

GATE_ON = bool(USERNAME and PASSWORD) and AUTH_ENABLED
COOKIE_NAME = "tradebot_session"
SESSION_TTL = 7 * 24 * 3600  # 7 days

_SECRET = (
    hashlib.sha256(f"sterling-trade-bot|{USERNAME}|{PASSWORD}".encode()).digest()
    if GATE_ON
    else b"gate-off"
)
_PASSWORD_HASH = hashlib.sha256(PASSWORD.encode()).digest() if GATE_ON else b""


def check_credentials(username: str, password: str) -> bool:
    if not GATE_ON:
        return False
    user_ok = hmac.compare_digest(
        hashlib.sha256((username or "").encode()).digest(),
        hashlib.sha256(USERNAME.encode()).digest(),
    )
    pass_ok = hmac.compare_digest(
        hashlib.sha256((password or "").encode()).digest(), _PASSWORD_HASH
    )
    return user_ok and pass_ok


def make_token() -> str:
    payload = f"{USERNAME}|{int(time.time()) + SESSION_TTL}"
    sig = hmac.new(_SECRET, payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(payload.encode()).decode() + "." + sig


def verify_token(token: str | None) -> bool:
    if not GATE_ON or not token:
        return False
    try:
        b64, sig = token.rsplit(".", 1)
        payload = base64.urlsafe_b64decode(b64.encode()).decode()
        expected = hmac.new(_SECRET, payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        user, exp = payload.rsplit("|", 1)
        return user == USERNAME and int(exp) > int(time.time())
    except Exception:
        return False


def cookie_kwargs() -> dict:
    """Set-Cookie flags. Secure everywhere except explicit local dev
    (TRADEBOT_DEV=1), where plain http://localhost must still work."""
    return {
        "key": COOKIE_NAME,
        "httponly": True,
        "samesite": "lax",
        "path": "/",
        "max_age": SESSION_TTL,
        "secure": os.environ.get("TRADEBOT_DEV") != "1",
    }
