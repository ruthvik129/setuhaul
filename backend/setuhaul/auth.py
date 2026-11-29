"""OTP-stub sign-in and cookie sessions.

    request(phone) -> challenge row (hashed code, 5 min expiry, 5 wrong tries per 10 min per phone)
    verify(phone, code) -> session token (secrets.token_urlsafe; only its sha256 is stored, 12 h expiry)

Drivers sign in with the 10 digits of drivers.phone; coordinators with staff_accounts.phone. There is no SMS
gateway: with SETUHAUL_DEMO != "0" the code is SETUHAUL_OTP_DEMO_CODE (default 246810) and the API returns it.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import math
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import timedelta
import os

from . import clock
from .db import row, rows

OTP_TTL = timedelta(minutes=5)
SESSION_TTL = timedelta(hours=12)
ATTEMPT_WINDOW = timedelta(minutes=10)
MAX_ATTEMPTS = 5
MAX_REQUESTS = 5
COOKIE_NAME = "sh_session"
CSRF_COOKIE_NAME = "sh_csrf"
CSRF_HEADER = "x-csrf-token"
NOT_REGISTERED = "This number is not registered with SetuHaul. Check the number your carrier or facility has on file."


class AuthError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass
class Principal:
    role: str            # driver | coordinator
    id: str              # driver_id | staff_id
    name: str
    facility_id: str | None = None


_req_lock = threading.Lock()
_requests: dict[str, deque] = defaultdict(deque)


def reset_limits() -> None:
    with _req_lock:
        _requests.clear()
    limiter.reset()


def demo_enabled() -> bool:
    return os.environ.get("SETUHAUL_DEMO", "1") != "0"


def demo_code() -> str:
    return os.environ.get("SETUHAUL_OTP_DEMO_CODE", "246810")


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    return digits[-10:] if len(digits) >= 10 else digits


def _hash(phone: str, code: str) -> str:
    return hashlib.sha256(f"setuhaul-otp:{phone}:{code}".encode()).hexdigest()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def find_account(conn: sqlite3.Connection, phone: str) -> Principal | None:
    if len(phone) != 10:
        return None
    staff = row(conn, "SELECT staff_id, name, facility_id FROM staff_accounts WHERE phone=?", (phone,))
    if staff:
        return Principal("coordinator", staff["staff_id"], staff["name"], staff["facility_id"])
    for d in rows(conn, "SELECT driver_id, driver_name, phone FROM drivers WHERE driver_status='ACTIVE'"):
        if normalize_phone(d["phone"]) == phone:
            return Principal("driver", d["driver_id"], d["driver_name"], None)
    return None


def request_otp(conn: sqlite3.Connection, raw_phone: str) -> dict:
    phone = normalize_phone(raw_phone)
    if find_account(conn, phone) is None:
        raise AuthError(404, NOT_REGISTERED)
    now = clock.now()
    with _req_lock:
        q = _requests[phone]
        while q and now - q[0] > ATTEMPT_WINDOW:
            q.popleft()
        if len(q) >= MAX_REQUESTS:
            raise AuthError(429, "Too many codes requested. Try again in a few minutes.")
        q.append(now)
    old = row(conn, "SELECT attempts, created_at FROM otp_challenges WHERE phone=?", (phone,))
    attempts = 0
    if old and now - clock.parse(old["created_at"]) < ATTEMPT_WINDOW:
        attempts = old["attempts"]
    if attempts >= MAX_ATTEMPTS:
        raise AuthError(429, "Too many wrong codes. Try again in a few minutes.")
    code = demo_code() if demo_enabled() else f"{secrets.randbelow(1_000_000):06d}"
    conn.execute("INSERT OR REPLACE INTO otp_challenges(phone, code_hash, attempts, created_at, expires_at) "
                 "VALUES (?,?,?,?,?)", (phone, _hash(phone, code), attempts, clock.iso(now), clock.iso(now + OTP_TTL)))
    out: dict = {"sent": True}
    if demo_enabled():
        out["demo_code"] = code
    return out


def verify_otp(conn: sqlite3.Connection, raw_phone: str, code: str) -> tuple[Principal, str]:
    phone = normalize_phone(raw_phone)
    account = find_account(conn, phone)
    if account is None:
        raise AuthError(404, NOT_REGISTERED)
    now = clock.now()
    ch = row(conn, "SELECT * FROM otp_challenges WHERE phone=?", (phone,))
    if ch is None:
        raise AuthError(400, "Request a code first.")
    if clock.parse(ch["expires_at"]) < now:
        conn.execute("DELETE FROM otp_challenges WHERE phone=?", (phone,))
        raise AuthError(400, "That code has expired. Request a new one.")
    if ch["attempts"] >= MAX_ATTEMPTS:
        raise AuthError(429, "Too many wrong codes. Try again in a few minutes.")
    conn.execute("UPDATE otp_challenges SET attempts = attempts + 1 WHERE phone=?", (phone,))
    if not hmac.compare_digest(ch["code_hash"], _hash(phone, (code or "").strip())):
        left = MAX_ATTEMPTS - ch["attempts"] - 1
        raise AuthError(401, f"That code is not right. {left} tries left." if left else "That code is not right.")
    conn.execute("DELETE FROM otp_challenges WHERE phone=?", (phone,))
    token = secrets.token_urlsafe(32)
    conn.execute("INSERT INTO auth_sessions(token_hash, role, subject_id, created_at, expires_at) VALUES (?,?,?,?,?)",
                 (_token_hash(token), account.role, account.id, clock.iso(now), clock.iso(now + SESSION_TTL)))
    return account, token


def principal_for_token(conn: sqlite3.Connection, token: str | None) -> Principal | None:
    if not token:
        return None
    s = row(conn, "SELECT role, subject_id, expires_at FROM auth_sessions WHERE token_hash=?", (_token_hash(token),))
    if s is None:
        return None
    if clock.parse(s["expires_at"]) < clock.now():
        conn.execute("DELETE FROM auth_sessions WHERE token_hash=?", (_token_hash(token),))
        return None
    if s["role"] == "coordinator":
        st = row(conn, "SELECT staff_id, name, facility_id FROM staff_accounts WHERE staff_id=?", (s["subject_id"],))
        return Principal("coordinator", st["staff_id"], st["name"], st["facility_id"]) if st else None
    d = row(conn, "SELECT driver_id, driver_name FROM drivers WHERE driver_id=?", (s["subject_id"],))
    return Principal("driver", d["driver_id"], d["driver_name"], None) if d else None


def end_session(conn: sqlite3.Connection, token: str | None) -> None:
    if token:
        conn.execute("DELETE FROM auth_sessions WHERE token_hash=?", (_token_hash(token),))


# ---------------------------------------------------------------------------- CSRF (synchronizer token per session)

def rotate_csrf(conn: sqlite3.Connection, token: str | None) -> str | None:
    """Issue a fresh CSRF token for a live session (only its sha256 is stored). None when there is no such session."""
    if principal_for_token(conn, token) is None:
        return None
    csrf = secrets.token_urlsafe(32)
    conn.execute("UPDATE auth_sessions SET csrf_hash=? WHERE token_hash=?", (_token_hash(csrf), _token_hash(token)))
    return csrf


def csrf_state(conn: sqlite3.Connection, token: str | None, presented: str | None) -> bool | None:
    """None: no live session (nothing to protect). True/False: the presented header matches the session's token."""
    if not token:
        return None
    s = row(conn, "SELECT csrf_hash, expires_at FROM auth_sessions WHERE token_hash=?", (_token_hash(token),))
    if s is None or clock.parse(s["expires_at"]) < clock.now():
        return None
    if not s["csrf_hash"] or not presented:
        return False
    return hmac.compare_digest(s["csrf_hash"], _token_hash(presented))


# ---------------------------------------------------------------------------- per-subject sliding-window limiter

class RateLimited(Exception):
    def __init__(self, retry_after: int):
        super().__init__("rate limited")
        self.retry_after = retry_after


class SlidingWindow:
    """In-process limiter keyed by subject. Per process only: with several workers each has its own counters, so a
    shared store would be needed there. The single engine service (one SQLite writer) is fine. Thread-safe."""

    def __init__(self, window_s: float = 60.0):
        self.window_s = window_s
        self.now = time.monotonic  # tests inject a fake clock here
        self._lock = threading.Lock()
        self._hits: dict[str, deque] = defaultdict(deque)

    def hit(self, key: str, limit: int) -> None:
        t = self.now()
        with self._lock:
            q = self._hits[key]
            while q and t - q[0] >= self.window_s:
                q.popleft()
            if len(q) >= limit:
                raise RateLimited(max(1, math.ceil(self.window_s - (t - q[0]))))
            q.append(t)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = SlidingWindow()


def env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
        return v if v > 0 else default
    except ValueError:
        return default
