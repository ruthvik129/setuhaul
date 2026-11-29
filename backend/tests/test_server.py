"""HTTP layer: OTP, role guards, board/cards/decide, stampede end to end, SSE. Temp DB, clock frozen at 10:42."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from setuhaul import auth, clock, db, engine, server, sim

DRIVER = "9000010006"
COORD = "9000020001"


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    work = tmp_path / "work.db"
    monkeypatch.setenv("SETUHAUL_DB", str(work))
    monkeypatch.setenv("SETUHAUL_SIM_DB", str(tmp_path / "sim.db"))
    monkeypatch.delenv("SETUHAUL_DEMO", raising=False)
    db.fresh_from_seed(work)
    auth.reset_limits()
    with TestClient(server.app) as c:
        yield c
    sim.end()


def sign_in(client: TestClient, phone: str) -> dict:
    r = client.post("/api/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200, r.text
    r = client.post("/api/auth/otp/verify", json={"phone": phone, "code": r.json()["demo_code"]})
    assert r.status_code == 200, r.text
    client.headers["X-CSRF-Token"] = client.cookies.get("sh_csrf")
    return r.json()


# ------------------------------------------------------------------------------------ auth

def test_health_is_public(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and body["now_hhmm"] == "10:42" and body["demo"] is True
    assert body["llm_mode"] in ("unconfigured", "openrouter")
    assert body["llm_configured"] is (body["llm_mode"] == "openrouter")


def test_otp_flow_sets_httponly_cookie(client):
    r = client.post("/api/auth/otp/request", json={"phone": DRIVER})
    assert r.json() == {"sent": True, "demo_code": "246810"}
    r = client.post("/api/auth/otp/verify", json={"phone": DRIVER, "code": "246810"})
    assert r.status_code == 200
    assert r.json() == {"role": "driver", "id": "DRV006", "name": "Manoj Sharma"}
    cookie = r.headers["set-cookie"].lower()
    assert "sh_session=" in cookie and "httponly" in cookie and "samesite=lax" in cookie
    me = client.get("/api/auth/me").json()
    assert me["role"] == "driver" and me["id"] == "DRV006"
    client.headers["X-CSRF-Token"] = client.cookies.get("sh_csrf")
    client.post("/api/auth/logout")
    assert client.get("/api/auth/me").status_code == 401


def test_demo_code_hidden_when_demo_off(client, monkeypatch):
    monkeypatch.setenv("SETUHAUL_DEMO", "0")
    r = client.post("/api/auth/otp/request", json={"phone": DRIVER})
    assert r.status_code == 200 and "demo_code" not in r.json()
    assert client.post("/api/auth/otp/verify", json={"phone": DRIVER, "code": "246810"}).status_code == 401


def test_unknown_phone_is_404(client):
    r = client.post("/api/auth/otp/request", json={"phone": "9111111111"})
    assert r.status_code == 404 and "not registered" in r.json()["detail"]


def test_wrong_code_then_rate_limit(client):
    client.post("/api/auth/otp/request", json={"phone": DRIVER})
    for _ in range(5):
        assert client.post("/api/auth/otp/verify", json={"phone": DRIVER, "code": "000000"}).status_code == 401
    assert client.post("/api/auth/otp/verify", json={"phone": DRIVER, "code": "246810"}).status_code == 429
    assert client.post("/api/auth/otp/request", json={"phone": DRIVER}).status_code == 429


def test_otp_expires_after_five_minutes(client):
    client.post("/api/auth/otp/request", json={"phone": DRIVER})
    clock.set_now(clock.now() + auth.OTP_TTL + timedelta(seconds=1), frozen=True)
    r = client.post("/api/auth/otp/verify", json={"phone": DRIVER, "code": "246810"})
    assert r.status_code == 400 and "expired" in r.json()["detail"]


def test_code_and_token_are_stored_hashed(client):
    client.post("/api/auth/otp/request", json={"phone": DRIVER})
    with db.connection() as conn:
        stored = conn.execute("SELECT code_hash FROM otp_challenges WHERE phone=?", (DRIVER,)).fetchone()[0]
    assert "246810" not in stored and len(stored) == 64
    sign_in(client, DRIVER)
    with db.connection() as conn:
        tok = conn.execute("SELECT token_hash FROM auth_sessions").fetchone()[0]
    assert tok != client.cookies.get("sh_session") and len(tok) == 64


# ------------------------------------------------------------------------------------ guards

def test_no_cookie_is_401(client):
    for method, path in [("get", "/api/driver/state"), ("get", "/api/coord/board"), ("get", "/api/coord/cards"),
                         ("get", "/api/coord/log"), ("get", "/api/events"), ("post", "/api/coord/reset")]:
        assert getattr(client, method)(path).status_code == 401, path


def test_driver_cannot_call_coordinator_routes(client):
    sign_in(client, DRIVER)
    assert client.get("/api/coord/board").status_code == 403
    assert client.get("/api/coord/cards").status_code == 403
    assert client.post("/api/coord/sim/stampede", json={"n": 4}).status_code == 403
    assert client.post("/api/coord/reset").status_code == 403


def test_coordinator_cannot_call_driver_routes(client):
    sign_in(client, COORD)
    assert client.get("/api/driver/state").status_code == 403
    assert client.post("/api/driver/message", json={"text": "hi", "client_message_id": "c1"}).status_code == 403


def test_driver_routes_503_when_agent_missing(client, monkeypatch):
    sign_in(client, DRIVER)
    real = server.importlib.import_module

    def fake(name, *a, **k):
        if name == "setuhaul.agent":
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(server.importlib, "import_module", fake)
    r = client.get("/api/driver/state")
    assert r.status_code == 503 and "agent" in r.json()["detail"]


def test_driver_routes_503_without_openrouter_key(client, monkeypatch):
    """No offline mode: without OPENROUTER_API_KEY every driver route says so plainly."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    sign_in(client, DRIVER)
    assert client.get("/api/health").json()["llm_configured"] is False
    for method, path, body in [("get", "/api/driver/state", None),
                               ("post", "/api/driver/message", {"text": "hi", "client_message_id": "c1"}),
                               ("post", "/api/driver/action", {"type": "contact_coordinator",
                                                               "client_message_id": "c2"})]:
        r = getattr(client, method)(path, **({"json": body} if body else {}))
        assert r.status_code == 503 and "OPENROUTER_API_KEY" in r.json()["detail"], path


def test_driver_routes_with_key_and_confirm_action(client, monkeypatch):
    from agent_fakes import Fakes

    from setuhaul import agent
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-used")
    fakes = Fakes()
    monkeypatch.setattr(agent, "get_agents", lambda: fakes.agents)
    sign_in(client, DRIVER)
    state = client.get("/api/driver/state").json()
    assert state["llm_mode"] == "openrouter" and state["pending_confirmation"] is None
    r = client.post("/api/driver/action", json={"type": "confirm_booking", "token": "forged",
                                                 "client_message_id": "c9"})
    assert r.status_code == 200 and r.json()["status_box"] == "CONFIRMED"   # nothing changed, nothing booked


# ------------------------------------------------------------------------------------ coordinator

def test_board_shape(client):
    sign_in(client, COORD)
    b = client.get("/api/coord/board").json()
    assert b["facility"]["id"] == "FAC-JAI-01"
    assert b["now_hhmm"] == "10:42" and b["day"] == "Tue 4 Aug"
    assert len(b["docks"]) == 6 and b["slots"] and "waitlist" in b and "dock_events" in b
    s = b["slots"][0]
    assert {"slot_id", "dock_code", "start_hhmm", "end_hhmm", "slot_status", "holder"} <= set(s)


def test_cards_and_decide(client):
    sign_in(client, COORD)
    cards = client.get("/api/coord/cards").json()["cards"]
    assert not [c for c in cards if "candidates" in c["payload"]]     # the seeded critical loads need no card
    with db.connection() as conn:                  # SHP1012 (NORMAL) holds D2 11:00; SHP1014 asks for a person
        conn.execute("INSERT INTO eta_updates(eta_update_id, shipment_id, source_type, reported_by_driver_id, "
                     "declared_eta_ts, confidence_code, created_at) VALUES ('ETA-T2','SHP1012','DRIVER_DECLARED',"
                     "'DRV012','2026-08-04T10:55:00+05:30','HIGH','2026-08-04T10:40:00+05:30')")
        shp = engine.load_shipment(conn, "SHP1012")
        assert engine.book_slot(conn, shipment_id="SHP1012", slot_id="SLOT-JAI-018",
                                cons=engine.default_constraints(conn, shp))["status"] == "BOOKED"
        assert engine.escalate(conn, reason_code="DRIVER_REQUEST", shipment_id="SHP1014", driver_id="DRV014",
                               thread_id="THR004", search=None, summary="Driver asked for a person.",
                               transcript=None, suggested_action=None, card_kind="DRIVER_REQUEST",
                               cons=engine.Constraints(eta=engine.clock.parse("2026-08-04T10:50:00+05:30"),
                                                       source="DRIVER_DECLARED"))["card"]
    cards = client.get("/api/coord/cards").json()["cards"]
    crit = next(c for c in cards if c["shipment_id"] == "SHP1014" and c["status"] == "OPEN")
    assert {"card_id", "slip_no", "priority_code", "title", "created_hhmm", "shipment_id"} <= set(crit)
    assert crit["payload"]["actions"] and "facts" in crit["payload"] and crit["payload"]["candidates"]
    cand = next(c for c in crit["payload"]["candidates"] if c["slot_id"] == "SLOT-JAI-018")
    r = client.post(f"/api/coord/cards/{crit['card_id']}/decide",
                    json={"action": "approve_move", "candidate_slot_id": cand["slot_id"],
                          "fingerprint": cand["fingerprint"]})
    assert r.status_code == 200 and r.json()["status"] == "COMMITTED"
    again = client.post(f"/api/coord/cards/{crit['card_id']}/decide", json={"action": "resolve"})
    assert again.json()["status"] == "REFUSED"
    assert client.post("/api/coord/cards/NOPE/decide", json={"action": "resolve"}).status_code == 404
    assert any("resolved" in ln["text"] for ln in client.get("/api/coord/log").json()["lines"])


def test_coordinator_scoped_to_own_facility(client):
    sign_in(client, "9000020002")  # Gurugram
    with db.connection() as conn:
        card = conn.execute("SELECT card_id FROM coordinator_cards WHERE facility_id='FAC-JAI-01' LIMIT 1").fetchone()
    assert client.post(f"/api/coord/cards/{card[0]}/decide", json={"action": "resolve"}).status_code == 403
    assert client.get("/api/coord/board").json()["facility"]["id"] == "FAC-GGN-01"


def test_reset_restores_seed_and_keeps_session(client):
    sign_in(client, COORD)
    card = client.get("/api/coord/cards").json()["cards"][0]
    client.post(f"/api/coord/cards/{card['card_id']}/decide", json={"action": "resolve"})
    assert client.post("/api/coord/reset").json()["ok"] is True
    assert client.get("/api/auth/me").status_code == 200
    after = next(c for c in client.get("/api/coord/cards").json()["cards"] if c["slip_no"] == card["slip_no"])
    assert after["status"] == "OPEN"


# ------------------------------------------------------------------------------------ stampede

def test_stampede_end_to_end(client):
    sign_in(client, COORD)
    n = 12
    r = client.post("/api/coord/sim/stampede", json={"n": n})
    assert r.status_code == 200 and r.json()["sim_id"].startswith("SIM-")
    sim.wait(90)
    st = client.get("/api/coord/sim/state").json()
    assert st["running"] is False and st.get("summary"), st
    s = st["summary"]
    assert "error" not in s, s
    assert s["racers"] == n and s["double_bookings"] == 0 and s["integrity_ok"] is True
    assert s["bookings"] + s["escalations"] == n
    assert s["bookings"] == s["won"] + s["alternatives"]
    assert st["targets"] and sum(st["targets"].values()) == n

    sconn = db.connect(db.sim_db_path())
    try:
        for slot_id, count in st["targets"].items():
            if count > 1:
                active = sconn.execute("SELECT COUNT(*) FROM appointments WHERE slot_id=? AND appointment_status IN "
                                       "('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')", (slot_id,)).fetchone()[0]
                assert active == 1, f"{slot_id}: {active} active bookings"
        assert engine.integrity_report(sconn)["ok"]
        outcomes = [json.loads(x[0]) for x in
                    sconn.execute("SELECT payload_json FROM event_log WHERE kind='sim.outcome'")]
        assert len(outcomes) == n
        assert sum(o["outcome"] == "WON" for o in outcomes) == s["won"]
        assert sconn.execute("SELECT COUNT(*) FROM event_log WHERE kind='sim.summary'").fetchone()[0] == 1
    finally:
        sconn.close()

    live = db.connect()
    try:
        assert live.execute("SELECT COUNT(*) FROM shipments WHERE shipment_id LIKE 'SIM-%'").fetchone()[0] == 0
    finally:
        live.close()
    assert client.get("/api/coord/board?sim=1").status_code == 200
    assert client.post("/api/coord/sim/end").json()["ok"] is True
    assert not db.sim_db_path().exists()
    assert client.get("/api/coord/sim/state").json()["running"] is False


def test_second_stampede_while_running_is_409(client):
    sign_in(client, COORD)
    with sim._lock:
        sim._state["running"] = True
    try:
        assert client.post("/api/coord/sim/stampede", json={"n": 4}).status_code == 409
    finally:
        with sim._lock:
            sim._state["running"] = False


# ------------------------------------------------------------------------------------ SSE

def _collect(principal: auth.Principal, last_id: int | None, want: str, trigger) -> list[str]:
    async def run() -> list[str]:
        frames: list[str] = []
        done = False

        async def disconnected() -> bool:
            return done

        gen = server.event_stream(principal, 0, last_id, disconnected, poll=0.05)
        task = None
        async for frame in gen:
            frames.append(frame)
            if task is None:
                task = asyncio.create_task(asyncio.to_thread(trigger))
            if f"event: {want}" in frame:
                done = True
                break
        await gen.aclose()
        if task:
            await task
        return frames

    return asyncio.run(asyncio.wait_for(run(), timeout=15))


def _book_something() -> None:
    with db.connection() as conn:
        shp = engine.load_shipment(conn, "SHP1006")
        cons = engine.default_constraints(conn, shp)
        opt = next(o for o in engine.search_options(conn, "SHP1006", cons)["options"] if not o["needs_approval"])
        out = engine.book_slot(conn, shipment_id="SHP1006", slot_id=opt["slot_id"], cons=cons,
                               actor_driver_id=shp["driver_id"])
        assert out["status"] == "BOOKED", out


def test_sse_emits_named_event_after_booking(client):
    coordp = auth.Principal("coordinator", "COORD-JAI-1", "c", "FAC-JAI-01")
    frames = _collect(coordp, None, "appointment.booked", _book_something)
    assert frames[0].startswith("retry:")
    hit = next(f for f in frames if "event: appointment.booked" in f)
    lines = hit.strip().split("\n")
    assert lines[0].startswith("id: ") and lines[1] == "event: appointment.booked"
    data = json.loads(lines[2][len("data: "):])
    assert data["kind"] == "appointment.booked" and data["facility_id"] == "FAC-JAI-01"
    assert data["event_id"] == int(lines[0][4:]) and data["payload"]["shipment_id"] == "SHP1006"


def test_sse_last_event_id_replay_and_driver_filter(client):
    _book_something()
    with db.connection() as conn:
        owner = engine.load_shipment(conn, "SHP1006")["driver_id"]
    mine = auth.Principal("driver", owner, "d", None)
    other = auth.Principal("driver", "DRV015" if owner != "DRV015" else "DRV014", "o", None)

    mine_frames = _collect(mine, 0, "appointment.booked", lambda: None)
    assert any("event: appointment.booked" in f for f in mine_frames)
    assert not any("event: card.opened" in f for f in mine_frames)  # drivers never see coordinator cards

    async def drain() -> list[str]:
        calls = 0

        async def disc() -> bool:
            nonlocal calls
            calls += 1
            return calls > 3

        return [f async for f in server.event_stream(other, 0, 0, disc, poll=0.01)]

    assert not any("SHP1006" in f for f in asyncio.run(drain()))


def test_ticker_step_runs_the_idle_offer_sweep(client, monkeypatch):
    from setuhaul import agent
    calls = []
    monkeypatch.setattr(agent, "sweep_idle_offers", lambda conn, **kw: calls.append(conn) or [])
    server.tick_once()
    assert len(calls) == 1
    monkeypatch.setattr(agent, "sweep_idle_offers", lambda conn, **kw: 1 / 0)
    server.tick_once()                                       # a failing sweep is logged, never raised
