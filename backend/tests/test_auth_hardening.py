"""Cookie flags, CSRF, Origin check, rate limits and the AgentCore service route. Temp DB, clock frozen."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from setuhaul import auth, db, server, sim

DRIVER = "9000010006"
DRIVER2 = "9000010001"
COORD = "9000020001"
MSG = {"text": "hi", "client_message_id": "c1"}


@pytest.fixture
def make_client(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SETUHAUL_DB", str(tmp_path / "work.db"))
    monkeypatch.setenv("SETUHAUL_SIM_DB", str(tmp_path / "sim.db"))
    monkeypatch.delenv("SETUHAUL_DEMO", raising=False)
    for k in ("SETUHAUL_COOKIE_SECURE", "SETUHAUL_TRUST_PROXY", "SETUHAUL_SERVICE_KEY",
              "SETUHAUL_RATE_DRIVER_PER_MIN", "SETUHAUL_RATE_COORD_PER_MIN", "SETUHAUL_ALLOWED_ORIGINS"):
        monkeypatch.delenv(k, raising=False)
    db.fresh_from_seed(tmp_path / "work.db")
    auth.reset_limits()
    opened: list[TestClient] = []

    def make(base_url: str = "http://testserver") -> TestClient:
        c = TestClient(server.app, base_url=base_url)
        c.__enter__()
        opened.append(c)
        return c

    yield make
    for c in opened:
        c.__exit__(None, None, None)
    sim.end()


@pytest.fixture
def client(make_client):
    return make_client()


@pytest.fixture
def fake_agent(monkeypatch):
    class Agent:
        @staticmethod
        def handle_message(conn, driver_id, text, cmid):
            return {"driver_id": driver_id, "text": text}

        @staticmethod
        def handle_action(conn, driver_id, action, cmid):
            return {"driver_id": driver_id}

    monkeypatch.setattr(server, "driver_agent", lambda: Agent)


def verify(client: TestClient, phone: str):
    code = client.post("/api/auth/otp/request", json={"phone": phone}).json()["demo_code"]
    r = client.post("/api/auth/otp/verify", json={"phone": phone, "code": code})
    assert r.status_code == 200, r.text
    return r


def sign_in(client: TestClient, phone: str) -> str:
    verify(client, phone)
    csrf = client.cookies.get("sh_csrf")
    client.headers["X-CSRF-Token"] = csrf
    return csrf


def set_cookie_headers(r) -> dict[str, str]:
    return {h.split("=", 1)[0]: h.lower() for h in r.headers.get_list("set-cookie")}


# ------------------------------------------------------------------------------------ cookie flags

def test_verify_sets_session_and_csrf_cookies(client):
    c = set_cookie_headers(verify(client, DRIVER))
    assert "httponly" in c["sh_session"] and "samesite=lax" in c["sh_session"]
    assert "httponly" not in c["sh_csrf"] and "samesite=strict" in c["sh_csrf"]


@pytest.mark.parametrize("env,trust,base,headers,secure", [
    (None, None, "http://testserver", {}, False),
    (None, None, "https://testserver", {}, True),
    (None, None, "http://testserver", {"X-Forwarded-Proto": "https"}, False),   # not trusted
    (None, "1", "http://testserver", {"X-Forwarded-Proto": "https"}, True),
    (None, "1", "http://testserver", {"X-Forwarded-Proto": "http"}, False),
    ("1", None, "http://testserver", {}, True),
    ("0", None, "https://testserver", {}, False),
    ("0", "1", "http://testserver", {"X-Forwarded-Proto": "https"}, False),
])
def test_cookie_secure_modes(make_client, monkeypatch, env, trust, base, headers, secure):
    if env is not None:
        monkeypatch.setenv("SETUHAUL_COOKIE_SECURE", env)
    if trust is not None:
        monkeypatch.setenv("SETUHAUL_TRUST_PROXY", trust)
    c = make_client(base)
    code = c.post("/api/auth/otp/request", json={"phone": DRIVER}).json()["demo_code"]
    r = c.post("/api/auth/otp/verify", json={"phone": DRIVER, "code": code}, headers=headers)
    cookies = set_cookie_headers(r)
    assert ("secure" in cookies["sh_session"].split("; ")) is secure
    assert ("secure" in cookies["sh_csrf"].split("; ")) is secure


# ------------------------------------------------------------------------------------ CSRF

def test_csrf_hash_stored_not_token(client):
    sign_in(client, DRIVER)
    with db.connection() as conn:
        h = conn.execute("SELECT csrf_hash FROM auth_sessions").fetchone()[0]
    assert len(h) == 64 and h != client.cookies.get("sh_csrf")


def test_unsafe_request_needs_matching_token(make_client, fake_agent):
    a, b = make_client(), make_client()
    ta = sign_in(a, DRIVER)
    tb = sign_in(b, DRIVER2)
    a.headers.pop("X-CSRF-Token")
    r = a.post("/api/driver/message", json=MSG)
    assert r.status_code == 403 and r.json() == {"detail": "CSRF token missing or invalid. Reload the page."}
    assert a.post("/api/driver/message", json=MSG, headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert a.post("/api/driver/message", json=MSG, headers={"X-CSRF-Token": tb}).status_code == 403
    r = a.post("/api/driver/message", json=MSG, headers={"X-CSRF-Token": ta})
    assert r.status_code == 200 and r.json()["driver_id"] == "DRV006"
    # GET routes unaffected
    assert a.get("/api/auth/me").status_code == 200
    assert a.get("/api/health").status_code == 200


def test_unauthenticated_unsafe_is_401_not_csrf(client):
    assert client.post("/api/coord/reset").status_code == 401
    assert client.post("/api/driver/message", json=MSG).status_code == 401


def test_origin_must_be_allowed(client, fake_agent, monkeypatch):
    sign_in(client, DRIVER)
    r = client.post("/api/driver/message", json=MSG, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    ok = client.post("/api/driver/message", json=MSG, headers={"Origin": "http://localhost:3000"})
    assert ok.status_code == 200
    monkeypatch.setenv("SETUHAUL_ALLOWED_ORIGINS", "https://app.example.com, http://localhost:3000")
    assert client.post("/api/driver/message", json=MSG, headers={"Origin": "https://app.example.com"}).status_code == 200
    assert client.get("/api/auth/me", headers={"Origin": "https://evil.example"}).status_code == 200


def test_otp_routes_exempt(client):
    assert client.post("/api/auth/otp/request", json={"phone": DRIVER}).status_code == 200
    r = client.post("/api/auth/otp/verify", json={"phone": DRIVER, "code": "246810"})
    assert r.status_code == 200


def test_csrf_endpoint_rotates(client, fake_agent):
    old = sign_in(client, DRIVER)
    assert client.get("/api/auth/csrf").status_code == 200
    new = client.cookies.get("sh_csrf")
    assert new and new != old
    assert client.post("/api/driver/message", json=MSG, headers={"X-CSRF-Token": old}).status_code == 403
    assert client.post("/api/driver/message", json=MSG, headers={"X-CSRF-Token": new}).status_code == 200


def test_csrf_endpoint_needs_session(client):
    assert client.get("/api/auth/csrf").status_code == 401


def test_logout_clears_cookies_and_token(client, fake_agent):
    csrf = sign_in(client, DRIVER)
    token = client.cookies.get("sh_session")
    r = client.post("/api/auth/logout")
    assert r.status_code == 200
    cleared = set_cookie_headers(r)
    assert "sh_session" in cleared and "sh_csrf" in cleared
    assert all("max-age=0" in v or "expires=" in v for v in cleared.values())
    client.cookies.set("sh_session", token)
    assert client.get("/api/auth/me").status_code == 401
    assert client.post("/api/driver/message", json=MSG, headers={"X-CSRF-Token": csrf}).status_code == 401


def test_logout_without_header_is_refused(client):
    sign_in(client, DRIVER)
    client.headers.pop("X-CSRF-Token")
    assert client.post("/api/auth/logout").status_code == 403
    assert client.get("/api/auth/me").status_code == 200


def _deps(dependant) -> set:
    out = set()
    for d in dependant.dependencies:
        out.add(d.call)
        out |= _deps(d)
    return out


EXEMPT = {("POST", "/api/auth/otp/request"), ("POST", "/api/auth/otp/verify"), ("POST", "/api/agent/driver/message")}


def test_every_unsafe_route_enforces_csrf():
    checked = 0
    for r in server.app.routes:
        if not isinstance(r, APIRoute):
            continue
        for m in r.methods & {"POST", "PUT", "PATCH", "DELETE"}:
            if (m, r.path) in EXEMPT or r.path == "/api/health":
                continue
            assert server.require_csrf in _deps(r.dependant), f"{m} {r.path} does not enforce CSRF"
            checked += 1
    assert checked >= 8
    # the exempt service route must instead require the service key
    svc = next(r for r in server.app.routes if getattr(r, "path", "") == "/api/agent/driver/message")
    assert server.require_service_key in _deps(svc.dependant)


# ------------------------------------------------------------------------------------ rate limits

def test_driver_rate_limit_per_driver_and_recovers(make_client, fake_agent):
    a, b = make_client(), make_client()
    sign_in(a, DRIVER)
    sign_in(b, DRIVER2)
    now = [1000.0]
    auth.limiter.now = lambda: now[0]
    try:
        for i in range(20):
            assert a.post("/api/driver/message", json=MSG).status_code == 200, i
        r = a.post("/api/driver/message", json=MSG)
        assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1 and isinstance(r.json()["detail"], str)
        # message and action share the budget
        assert a.post("/api/driver/action", json={"type": "BOOK", "client_message_id": "x"}).status_code == 429
        assert b.post("/api/driver/message", json=MSG).status_code == 200
        now[0] += 61
        assert a.post("/api/driver/message", json=MSG).status_code == 200
    finally:
        auth.limiter.now = time.monotonic


def test_driver_limit_env_and_reads_not_limited(client, fake_agent, monkeypatch):
    monkeypatch.setenv("SETUHAUL_RATE_DRIVER_PER_MIN", "2")
    sign_in(client, DRIVER)
    for _ in range(2):
        assert client.post("/api/driver/message", json=MSG).status_code == 200
    assert client.post("/api/driver/message", json=MSG).status_code == 429
    for _ in range(5):
        assert client.get("/api/auth/me").status_code == 200


def test_coordinator_unsafe_routes_limited(client, monkeypatch):
    monkeypatch.setenv("SETUHAUL_RATE_COORD_PER_MIN", "3")
    sign_in(client, COORD)
    for _ in range(3):
        assert client.post("/api/coord/sim/end").status_code == 200
    r = client.post("/api/coord/sim/end")
    assert r.status_code == 429 and "Retry-After" in r.headers
    for _ in range(5):
        assert client.get("/api/coord/cards").status_code == 200


# ------------------------------------------------------------------------------------ service route

def _driver_token(make_client, phone=DRIVER) -> str:
    c = make_client()
    verify(c, phone)
    return c.cookies.get("sh_session")


def test_service_route_key_rules(make_client, monkeypatch, fake_agent):
    tok = _driver_token(make_client)
    c = make_client()
    body = {"driver_token": tok, "text": "hi", "client_message_id": "s1"}
    assert c.post("/api/agent/driver/message", json=body, headers={"X-Service-Key": "k"}).status_code == 503
    assert c.post("/api/agent/driver/message", json=body).status_code == 503  # never open
    monkeypatch.setenv("SETUHAUL_SERVICE_KEY", "s3cret")
    assert c.post("/api/agent/driver/message", json=body).status_code == 401
    assert c.post("/api/agent/driver/message", json=body, headers={"X-Service-Key": "nope"}).status_code == 403
    r = c.post("/api/agent/driver/message", json=body, headers={"X-Service-Key": "s3cret"})
    assert r.status_code == 200 and r.json() == {"driver_id": "DRV006", "text": "hi"}


def test_service_route_identity_from_token_only(make_client, monkeypatch, fake_agent):
    monkeypatch.setenv("SETUHAUL_SERVICE_KEY", "s3cret")
    tok = _driver_token(make_client)
    coord = _driver_token(make_client, COORD)
    c = make_client()
    h = {"X-Service-Key": "s3cret"}
    base = {"text": "hi", "client_message_id": "s1"}
    assert c.post("/api/agent/driver/message", json={**base, "driver_token": coord}, headers=h).status_code == 403
    assert c.post("/api/agent/driver/message", json={**base, "driver_token": "bogus"}, headers=h).status_code == 401
    r = c.post("/api/agent/driver/message", json={**base, "driver_token": tok, "driver_id": "DRV001"}, headers=h)
    assert r.status_code == 200 and r.json()["driver_id"] == "DRV006"
    assert "set-cookie" not in r.headers


def test_service_route_shares_driver_rate_limit(make_client, monkeypatch, fake_agent):
    monkeypatch.setenv("SETUHAUL_SERVICE_KEY", "s3cret")
    monkeypatch.setenv("SETUHAUL_RATE_DRIVER_PER_MIN", "1")
    tok = _driver_token(make_client)
    c = make_client()
    body = {"driver_token": tok, "text": "hi", "client_message_id": "s1"}
    h = {"X-Service-Key": "s3cret"}
    assert c.post("/api/agent/driver/message", json=body, headers=h).status_code == 200
    assert c.post("/api/agent/driver/message", json=body, headers=h).status_code == 429


def test_migration_is_idempotent(client):
    with db.connection() as conn:
        db.migrate(conn)
        db.migrate(conn)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(auth_sessions)")]
    assert cols.count("csrf_hash") == 1
