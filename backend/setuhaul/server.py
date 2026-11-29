"""SetuHaul HTTP service: REST + SSE over the engine. Run: uvicorn setuhaul.server:app --port 8000

    browser --/api/*--> Next rewrite --> FastAPI --> engine.py (SQLite, WAL)
                                            |--> chat/store.py (driver chats: chat_messages rows +
                                            |              conversation_state, same SQLite database)
                                            |--> agent.py (imported lazily; driver routes 503 without
                                            |              OPENROUTER_API_KEY: no offline mode)
                                            |--> sim.py   (stampede on a copied DB, own threads)
                                            |--> scheduler (facility re-plan, CP-SAT; proposes, never books)
                                            `--> ticker   (every 15 s: expire_pending + detect_invalidated
                                                           + debounced scheduler re-plan after disruptions)
    SSE: poll event_log every 300 ms (work DB, plus the sim DB when ?sim=1), named events, id = event_id.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import importlib
import json
import os
import threading
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Iterator

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import auth, clock, db, engine, scheduler, sim
from .auth import COOKIE_NAME, CSRF_COOKIE_NAME, CSRF_HEADER, AuthError, Principal, RateLimited
from .db import row, rows

TICK_SECONDS = 15
POLL_SECONDS = 0.3
HEARTBEAT_SECONDS = 15
SIM_ID_OFFSET = 1_000_000_000
DB_LOCK = threading.RLock()  # reset vs ticker


# ---------------------------------------------------------------------------- startup / ticker

def init_work_db() -> None:
    path = db.work_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        db.fresh_from_seed(path)
    with db.connection(path) as conn:
        db.migrate(conn)
        engine.bootstrap(conn)


def tick_once() -> None:
    with DB_LOCK, db.connection() as conn:
        engine.expire_pending(conn)
        for f in rows(conn, "SELECT facility_id FROM facilities WHERE active_flag=1"):
            engine.detect_invalidated(conn, f["facility_id"])
            try:
                engine.refresh_critical_cards(conn, f["facility_id"])
            except Exception as exc:  # a failed redraw must not stop the ticker
                print(f"[ticker] critical cards {f['facility_id']} {type(exc).__name__}: {exc}", flush=True)
        try:
            agent_module().sweep_idle_offers(conn)
        except Exception as exc:  # a failed sweep must not stop the other steps or the ticker
            print(f"[ticker] sweep_idle_offers {type(exc).__name__}: {exc}", flush=True)
        for f in rows(conn, "SELECT facility_id FROM facilities WHERE active_flag=1"):
            try:
                scheduler.ticker_step(conn, f["facility_id"])
            except Exception as exc:  # a failed re-plan must not stop the ticker
                print(f"[ticker] scheduler {f['facility_id']} {type(exc).__name__}: {exc}", flush=True)


async def _ticker() -> None:
    while True:
        await asyncio.sleep(TICK_SECONDS)
        try:
            await asyncio.to_thread(tick_once)
        except Exception as exc:  # keep ticking; the next pass retries
            print(f"[ticker] {type(exc).__name__}: {exc}", flush=True)


def _warm_up() -> None:
    """Background: open each model connection so the first driver turn is not the slow one (agents.warm_up)."""
    from .agents import warm_up
    print(f"[warm-up] models {warm_up()}", flush=True)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    init_work_db()
    task = asyncio.create_task(_ticker())
    if llm_mode() == "openrouter" and os.environ.get("SETUHAUL_WARM_UP", "1") != "0":
        threading.Thread(target=_warm_up, name="setuhaul-warm-up", daemon=True).start()
    try:
        yield
    finally:
        task.cancel()


def allowed_origins() -> list[str]:
    """SETUHAUL_ALLOWED_ORIGINS (comma separated, default http://localhost:3000): CORS and the Origin check."""
    raw = os.environ.get("SETUHAUL_ALLOWED_ORIGINS", "http://localhost:3000")
    return [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]


app = FastAPI(title="SetuHaul Delay Desk", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=allowed_origins(), allow_credentials=True,
                   allow_methods=["GET", "POST"], allow_headers=["Content-Type", "Last-Event-ID", "X-CSRF-Token"])


@app.exception_handler(AuthError)
async def _auth_error(_: Request, exc: AuthError) -> JSONResponse:
    return JSONResponse({"detail": exc.detail}, status_code=exc.status)


@app.exception_handler(RateLimited)
async def _rate_limited(_: Request, exc: RateLimited) -> JSONResponse:
    return JSONResponse({"detail": "Too many requests. Wait a moment and try again."}, status_code=429,
                        headers={"Retry-After": str(exc.retry_after)})


# ---------------------------------------------------------------------------- cookies

def cookie_secure(request: Request) -> bool:
    """SETUHAUL_COOKIE_SECURE: 1 = always, 0 = never, auto (default) = Secure when the request is https
    (X-Forwarded-Proto: https counts only with SETUHAUL_TRUST_PROXY=1)."""
    mode = os.environ.get("SETUHAUL_COOKIE_SECURE", "auto").strip().lower()
    if mode == "1":
        return True
    if mode == "0":
        return False
    if request.url.scheme == "https":
        return True
    if os.environ.get("SETUHAUL_TRUST_PROXY") == "1":
        fwd = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return fwd == "https"
    return False


def _set_csrf_cookie(request: Request, response: Response, csrf: str) -> None:
    response.set_cookie(CSRF_COOKIE_NAME, csrf, max_age=int(auth.SESSION_TTL.total_seconds()), httponly=False,
                        samesite="strict", secure=cookie_secure(request), path="/")


# ---------------------------------------------------------------------------- dependencies

def get_conn() -> Iterator[Any]:
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


def current_principal(request: Request, conn=Depends(get_conn)) -> Principal:
    p = auth.principal_for_token(conn, request.cookies.get(COOKIE_NAME))
    if p is None:
        raise HTTPException(401, "Sign in first.")
    return p


CSRF_FAILED = "CSRF token missing or invalid. Reload the page."
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def require_csrf(request: Request, conn=Depends(get_conn)) -> None:
    """Unsafe methods: a present Origin must be allowed, and an authenticated session must send X-CSRF-Token that
    matches its stored hash. Safe methods pass. Without a session there is nothing to protect (the route's own
    principal dependency answers 401). Exempt by not depending on it: OTP request/verify and the service route."""
    if request.method not in UNSAFE:
        return
    origin = request.headers.get("origin")
    if origin is not None and origin.rstrip("/") not in allowed_origins():
        raise HTTPException(403, "Origin not allowed.")
    ok = auth.csrf_state(conn, request.cookies.get(COOKIE_NAME), request.headers.get(CSRF_HEADER))
    if ok is False:
        raise HTTPException(403, CSRF_FAILED)


def require_driver(p: Principal = Depends(current_principal), _csrf: None = Depends(require_csrf)) -> Principal:
    if p.role != "driver":
        raise HTTPException(403, "Drivers only.")
    return p


def require_coord(request: Request, p: Principal = Depends(current_principal),
                  _csrf: None = Depends(require_csrf)) -> Principal:
    if p.role != "coordinator" or not p.facility_id:
        raise HTTPException(403, "Coordinators only.")
    if request.method in UNSAFE:
        auth.limiter.hit(f"coord:{p.id}", auth.env_int("SETUHAUL_RATE_COORD_PER_MIN", 60))
    return p


def require_service_key(request: Request) -> None:
    """X-Service-Key must equal SETUHAUL_SERVICE_KEY. Unset env means 503: the route is never open."""
    expected = os.environ.get("SETUHAUL_SERVICE_KEY", "")
    if not expected:
        raise HTTPException(503, "service key not configured")
    given = request.headers.get("x-service-key")
    if not given:
        raise HTTPException(401, "Service key required.")
    if not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(403, "Invalid service key.")


def driver_chat(p: Principal = Depends(require_driver)) -> Principal:
    """Driver message + action share one per-driver budget (SETUHAUL_RATE_DRIVER_PER_MIN, default 20)."""
    auth.limiter.hit(f"driver:{p.id}", auth.env_int("SETUHAUL_RATE_DRIVER_PER_MIN", 20))
    return p


def agent_module():
    try:
        return importlib.import_module("setuhaul.agent")
    except ImportError:
        raise HTTPException(503, "The chat agent is not available yet (setuhaul.agent is not installed).")


def llm_mode() -> str:
    """"openrouter" or "unconfigured". There is no offline mode."""
    try:
        return importlib.import_module("setuhaul.llm").llm_mode()
    except Exception:
        return "unconfigured"


LLM_MISSING = ("The driver chat is not available: the server has no OPENROUTER_API_KEY. There is no offline mode. "
               "Add the key to backend/.env and restart the server.")


def driver_agent():
    """The agent module for driver routes: 503 while the agent is missing or the LLM key is not configured.
    Nothing is read or booked in either case."""
    mod = agent_module()
    if llm_mode() != "openrouter":
        raise HTTPException(503, LLM_MISSING)
    return mod


# ---------------------------------------------------------------------------- models

class PhoneBody(BaseModel):
    phone: str


class VerifyBody(BaseModel):
    phone: str
    code: str


class MessageBody(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    client_message_id: str = Field(min_length=1, max_length=100)


class ServiceMessageBody(BaseModel):
    driver_token: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=2000)
    client_message_id: str = Field(min_length=1, max_length=100)


class ActionBody(BaseModel):
    type: str
    slot_id: str | None = None
    offer_id: str | None = None
    shipment_id: str | None = None
    token: str | None = Field(None, max_length=100)
    client_message_id: str = Field(min_length=1, max_length=100)


class DecideBody(BaseModel):
    action: str
    candidate_slot_id: str | None = None
    fingerprint: str | None = None
    text: str | None = None
    move_ids: list[str] | None = None
    slot_id: str | None = None
    ignore_finish: bool = False


class StampedeBody(BaseModel):
    n: int = 10


# ---------------------------------------------------------------------------- health + auth

@app.get("/api/health")
def health() -> dict[str, Any]:
    now = clock.now()
    mode = llm_mode()
    return {"ok": True, "llm_mode": mode, "llm_configured": mode == "openrouter",
            "now": clock.iso(now),
            "now_hhmm": clock.hhmm(now), "demo": auth.demo_enabled()}


@app.post("/api/auth/otp/request")
def otp_request(body: PhoneBody, conn=Depends(get_conn)) -> dict[str, Any]:
    return auth.request_otp(conn, body.phone)


@app.post("/api/auth/otp/verify")
def otp_verify(body: VerifyBody, request: Request, response: Response, conn=Depends(get_conn)) -> dict[str, Any]:
    principal, token = auth.verify_otp(conn, body.phone, body.code)
    response.set_cookie(COOKIE_NAME, token, max_age=int(auth.SESSION_TTL.total_seconds()), httponly=True,
                        samesite="lax", secure=cookie_secure(request), path="/")
    _set_csrf_cookie(request, response, auth.rotate_csrf(conn, token))
    return {"role": principal.role, "id": principal.id, "name": principal.name}


@app.get("/api/auth/me")
def me(p: Principal = Depends(current_principal)) -> dict[str, Any]:
    out = {"role": p.role, "id": p.id, "name": p.name}
    if p.facility_id:
        out["facility_id"] = p.facility_id
    return out


@app.get("/api/auth/csrf")
def csrf(request: Request, response: Response, _: Principal = Depends(current_principal),
         conn=Depends(get_conn)) -> dict[str, Any]:
    """Re-issue (rotate) the CSRF cookie for the current session."""
    _set_csrf_cookie(request, response, auth.rotate_csrf(conn, request.cookies.get(COOKIE_NAME)))
    return {"ok": True}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response, conn=Depends(get_conn), _csrf: None = Depends(require_csrf)
           ) -> dict[str, Any]:
    auth.end_session(conn, request.cookies.get(COOKIE_NAME))
    secure = cookie_secure(request)
    response.delete_cookie(COOKIE_NAME, path="/", secure=secure, httponly=True, samesite="lax")
    response.delete_cookie(CSRF_COOKIE_NAME, path="/", secure=secure, httponly=False, samesite="strict")
    return {"ok": True}


# ---------------------------------------------------------------------------- driver

@app.get("/api/driver/state")
def driver_state(p: Principal = Depends(require_driver), conn=Depends(get_conn)) -> Any:
    return driver_agent().start_or_resume(conn, p.id)


@app.post("/api/driver/message")
def driver_message(body: MessageBody, p: Principal = Depends(driver_chat), conn=Depends(get_conn)) -> Any:
    return driver_agent().handle_message(conn, p.id, body.text, body.client_message_id)


@app.post("/api/agent/driver/message")
def agent_driver_message(body: ServiceMessageBody, _key: None = Depends(require_service_key),
                         conn=Depends(get_conn)) -> Any:
    """AgentCore -> engine. Not a browser route: no cookies, no CSRF. The driver is derived from the session token
    in the body alone; nothing else in the payload can name a driver."""
    p = auth.principal_for_token(conn, body.driver_token)
    if p is None:
        raise HTTPException(401, "Sign in first.")
    if p.role != "driver":
        raise HTTPException(403, "Drivers only.")
    auth.limiter.hit(f"driver:{p.id}", auth.env_int("SETUHAUL_RATE_DRIVER_PER_MIN", 20))
    return driver_agent().handle_message(conn, p.id, body.text, body.client_message_id)


@app.post("/api/driver/action")
def driver_action(body: ActionBody, p: Principal = Depends(driver_chat), conn=Depends(get_conn)) -> Any:
    action = body.model_dump(exclude={"client_message_id"}, exclude_none=True)
    return driver_agent().handle_action(conn, p.id, action, body.client_message_id)


# ---------------------------------------------------------------------------- coordinator

def _coord_conn(sim_flag: int, conn):
    """Board/log reads: the sim DB while a simulation exists and ?sim=1, else the work DB."""
    if sim_flag and sim.exists():
        c = db.connect(db.sim_db_path())
        return c, True
    return conn, False


@app.get("/api/coord/board")
def coord_board(sim: int = 0, p: Principal = Depends(require_coord), conn=Depends(get_conn)) -> Any:
    c, own = _coord_conn(sim, conn)
    try:
        return engine.board(c, p.facility_id)
    finally:
        if own:
            c.close()


@app.get("/api/coord/cards")
def coord_cards(p: Principal = Depends(require_coord), conn=Depends(get_conn)) -> dict[str, Any]:
    return {"cards": engine.list_cards(conn, p.facility_id)}


@app.post("/api/coord/cards/{card_id}/decide")
def coord_decide(card_id: str, body: DecideBody, p: Principal = Depends(require_coord),
                 conn=Depends(get_conn)) -> Any:
    res = engine.decide_card(conn, card_id, action=body.action, coordinator_id=p.id, facility_id=p.facility_id,
                             candidate_slot_id=body.candidate_slot_id, fingerprint=body.fingerprint, text=body.text,
                             move_ids=body.move_ids, slot_id=body.slot_id, ignore_finish=body.ignore_finish)
    if res.get("status") == "NOT_FOUND":
        raise HTTPException(404, res.get("reason", "Card not found."))
    if res.get("status") == "FORBIDDEN":
        raise HTTPException(403, res.get("reason", "Not your facility."))
    return res


@app.get("/api/coord/cards/{card_id}/book-options")
def coord_book_options(card_id: str, ignore_finish: int = 0, p: Principal = Depends(require_coord),
                       conn=Depends(get_conn)) -> dict[str, Any]:
    """Fresh slots the card's truck can use now. ignore_finish=1 drops only the driver's finish-by time."""
    card = engine._get_card(conn, card_id)
    if card is None:
        raise HTTPException(404, "Card not found.")
    if card["facility_id"] != p.facility_id:
        raise HTTPException(403, "Not your facility.")
    if card["status"] != "OPEN":
        raise HTTPException(409, "That card is already resolved.")
    res = engine.book_options(conn, card, ignore_finish=bool(ignore_finish))
    if res is None:
        raise HTTPException(409, "No booking is possible from this card.")
    return res


@app.post("/api/coord/schedule/propose")
def coord_schedule_propose(p: Principal = Depends(require_coord), conn=Depends(get_conn)) -> dict[str, Any]:
    """Facility re-plan on demand. Opens/refreshes the REPLAN_PROPOSAL card when worthwhile; never books."""
    return scheduler.propose_and_publish(conn, p.facility_id, reason=f"asked for by {p.id}")


@app.get("/api/coord/schedule/latest")
def coord_schedule_latest(p: Principal = Depends(require_coord), conn=Depends(get_conn)) -> Any:
    return scheduler.latest_plan(conn, p.facility_id)


@app.get("/api/coord/log")
def coord_log(sim: int = 0, p: Principal = Depends(require_coord), conn=Depends(get_conn)) -> dict[str, Any]:
    c, own = _coord_conn(sim, conn)
    try:
        return {"lines": engine.log(c, p.facility_id)}
    finally:
        if own:
            c.close()


@app.post("/api/coord/sim/stampede")
def sim_stampede(body: StampedeBody | None = None, p: Principal = Depends(require_coord)) -> dict[str, Any]:
    try:
        sim_id = sim.start_stampede(db.work_db_path(), (body.n if body else 10), p.facility_id)
    except sim.SimBusy as exc:
        raise HTTPException(409, str(exc))
    return {"sim_id": sim_id}


@app.get("/api/coord/sim/state")
def sim_state(_: Principal = Depends(require_coord)) -> dict[str, Any]:
    return sim.state()


@app.post("/api/coord/sim/end")
def sim_end(p: Principal = Depends(require_coord), conn=Depends(get_conn)) -> dict[str, Any]:
    sim.end()
    engine.record_event(conn, "sim.ended", p.facility_id, {"text": "Simulation ended"})
    return {"ok": True}


@app.post("/api/coord/reset")
def reset(p: Principal = Depends(require_coord)) -> dict[str, Any]:
    """Demo reset: fresh copy of the seed, bootstrap again, keep everyone signed in."""
    sim.end()
    path = db.work_db_path()
    tmp = path.with_name(path.name + ".reset")
    with DB_LOCK:
        with db.connection(path) as live:
            keep = rows(live, "SELECT * FROM auth_sessions")
        db.fresh_from_seed(tmp)
        clock.set_now(clock.DEFAULT_NOW, frozen=os.environ.get("SETUHAUL_CLOCK_MODE", "running") == "frozen")
        with db.connection(tmp) as fresh:
            for s in keep:
                fresh.execute("INSERT OR REPLACE INTO auth_sessions(token_hash, role, subject_id, created_at, "
                              "expires_at, csrf_hash) VALUES (?,?,?,?,?,?)",
                              (s["token_hash"], s["role"], s["subject_id"], s["created_at"], s["expires_at"],
                               s["csrf_hash"]))
            summary = engine.bootstrap(fresh)
            fresh.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        # Online backup into the live file: other connections stay valid, no file swap under them.
        with db.connection(tmp) as src, db.connection(path) as dst:
            src.backup(dst)
        for suffix in ("", "-wal", "-shm"):
            Path(str(tmp) + suffix).unlink(missing_ok=True)
    return {"ok": True, "bootstrap": summary}


# ---------------------------------------------------------------------------- SSE

def _frame(event_id: int, kind: str, data: dict[str, Any]) -> str:
    return f"id: {event_id}\nevent: {kind}\ndata: {json.dumps(data, separators=(',', ':'), default=str)}\n\n"


def _event_row(r: Any) -> dict[str, Any]:
    return {"event_id": r["event_id"], "kind": r["kind"], "ts": r["ts"], "hhmm": clock.hhmm(r["ts"]),
            "facility_id": r["facility_id"], "sim": bool(r["sim"]), "payload": json.loads(r["payload_json"])}


def _visible(p: Principal, ev: dict[str, Any], own_shipments: set[str]) -> bool:
    if p.role == "coordinator":
        return ev["facility_id"] in (p.facility_id, None)
    if not (ev["kind"] == "chat.message" or ev["kind"].startswith("appointment.")):
        return False
    pl = ev["payload"]
    return pl.get("driver_id") == p.id or (pl.get("shipment_id") in own_shipments)


async def event_stream(p: Principal, sim_flag: int, last_id: int | None,
                       is_disconnected: Callable[[], Awaitable[bool]], *, poll: float = POLL_SECONDS,
                       heartbeat: float = HEARTBEAT_SECONDS) -> AsyncIterator[str]:
    """Named SSE frames. Work events use id=event_id; sim-DB events use SIM_ID_OFFSET + event_id."""
    work = db.connect()
    sim_conn = None
    try:
        own = {r["shipment_id"] for r in rows(work, "SELECT shipment_id FROM shipments WHERE driver_id=?", (p.id,))} \
            if p.role == "driver" else set()
        if last_id is None:
            w_cur = (row(work, "SELECT COALESCE(MAX(event_id),0) AS m FROM event_log") or {"m": 0})["m"]
            s_cur = 0
        elif last_id >= SIM_ID_OFFSET:
            w_cur = (row(work, "SELECT COALESCE(MAX(event_id),0) AS m FROM event_log") or {"m": 0})["m"]
            s_cur = last_id - SIM_ID_OFFSET
        else:
            w_cur, s_cur = last_id, 0
        yield "retry: 2000\n: connected\n\n"
        idle = 0.0
        while True:
            if await is_disconnected():
                return
            sent = False
            sources = [(work, 0)]
            if sim_flag:
                if sim_conn is None and sim.exists():
                    sim_conn = db.connect(db.sim_db_path())
                elif sim_conn is not None and not db.sim_db_path().exists():
                    sim_conn.close()
                    sim_conn = None
                if sim_conn is not None:
                    sources.append((sim_conn, SIM_ID_OFFSET))
            for c, offset in sources:
                cur = s_cur if offset else w_cur
                try:
                    batch = c.execute("SELECT * FROM event_log WHERE event_id > ? ORDER BY event_id LIMIT 200",
                                      (cur,)).fetchall()
                except Exception:
                    continue
                for r in batch:
                    cur = r["event_id"]
                    ev = _event_row(r)
                    if _visible(p, ev, own):
                        sent = True
                        yield _frame(offset + r["event_id"], ev["kind"], ev)
                if offset:
                    s_cur = cur
                else:
                    w_cur = cur
            if sent:
                idle = 0.0
            else:
                idle += poll
                if idle >= heartbeat:
                    idle = 0.0
                    yield ": heartbeat\n\n"
            await asyncio.sleep(poll)
    finally:
        work.close()
        if sim_conn is not None:
            sim_conn.close()


@app.get("/api/events")
async def events(request: Request, sim: int = 0, p: Principal = Depends(current_principal)) -> StreamingResponse:
    raw = request.headers.get("last-event-id")
    last_id = int(raw) if raw and raw.isdigit() else None
    return StreamingResponse(event_stream(p, sim, last_id, request.is_disconnected),
                             media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                                      "Connection": "keep-alive"})
