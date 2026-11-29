"""SQLite as the only conversation store. The booking gate consumes its token once under concurrency (threads, separate
connections), chat messages are rows in the same transaction as the booking / swap / notice (a rollback leaves none),
every turn's messages land in chat_messages with the right sender / intent / ETA, the migration is idempotent and
leaves the supplied tables alone, and Redis is gone from the health route, the driver routes and the reset."""

from __future__ import annotations

import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest
from agent_fakes import Chat, check, escalate as call_escalate, finish, search
from test_engine import setup_swap
from test_server import COORD, DRIVER, client, sign_in  # noqa: F401  (client is a fixture)

from setuhaul import agent, clock, db, engine
from setuhaul.chat.store import ConvState, store as chat_store
from setuhaul.db import row, rows


@pytest.fixture(autouse=True)
def traces(monkeypatch, tmp_path):
    monkeypatch.setenv("SETUHAUL_TRACE_DIR", str(tmp_path / "traces"))


def chat_bookings(conn) -> int:
    return row(conn, "SELECT COUNT(*) AS n FROM appointments WHERE booking_source='DRIVER_CHAT' "
                     "AND length(appointment_id) > 8")["n"]


def armed(conn) -> Chat:
    c = Chat(conn, "DRV006")
    c.say("Reaching around 11:20, no time limit",
          x=dict(intent="REPORT_DELAY", arrival_time="11:20", approximate=True, no_finish_constraint=True),
          ex=[check("SHP1006", "11:20", "LOW"), search("SHP1006", "11:20", "LOW", "none"), finish("OFFER_OPTIONS")])
    c.say("book option 1", x=dict(intent="BOOK", chosen_option_index=1))
    assert c.r["pending_confirmation"] is not None and chat_bookings(conn) == 0
    return c


def conversation(conn, tid: str, driver: str, shipment: str) -> None:
    st = chat_store(conn)
    ts = clock.iso(clock.now())
    st.create(ConvState(tid, driver, "OFFERED", shipment, {}, opened_at=ts, updated_at=ts))


def rows_of(conn, tid: str) -> list[dict]:
    return rows(conn, "SELECT * FROM chat_messages WHERE thread_id=? ORDER BY rowid", (tid,))


# ------------------------------------------------------------------------------------------ gate atomicity

def test_two_concurrent_confirm_taps_book_once(booted, db_path):
    c = armed(booted)
    token = c.r["pending_confirmation"]["token"]
    barrier, results = threading.Barrier(2), []

    def tap(n: int) -> None:
        conn = db.connect(db_path)
        try:
            barrier.wait()
            results.append(agent.handle_action(conn, "DRV006", {"type": "confirm_booking", "token": token},
                                               f"race-{n}", agents=c.f.agents))
        finally:
            conn.close()

    threads = [threading.Thread(target=tap, args=(n,)) for n in (1, 2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(results) == 2 and chat_bookings(booted) == 1
    texts = [m["text"] for r in results for m in r["messages"] if m["id"] in r["new_message_ids"]]
    assert sum("not valid any more" in t for t in texts) == 1
    assert chat_store(booted).peek_confirmation(c.r["thread_id"]) is None        # never re-armed


def test_two_concurrent_typed_yes_book_once(booted, db_path):
    c = armed(booted)
    barrier, results = threading.Barrier(2), []

    def say_yes(n: int) -> None:
        conn = db.connect(db_path)
        try:
            barrier.wait()
            results.append(agent.handle_message(conn, "DRV006", "yes", f"yes-{n}", agents=c.f.agents))
        finally:
            conn.close()

    threads = [threading.Thread(target=say_yes, args=(n,)) for n in (1, 2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(results) == 2 and chat_bookings(booted) == 1


def test_a_typed_yes_and_a_confirm_tap_race_to_one_booking(booted, db_path):
    c = armed(booted)
    token = c.r["pending_confirmation"]["token"]
    barrier, results = threading.Barrier(2), []

    def yes() -> None:
        conn = db.connect(db_path)
        try:
            barrier.wait()
            results.append(agent.handle_message(conn, "DRV006", "yes", "yes-1", agents=c.f.agents))
        finally:
            conn.close()

    def tap() -> None:
        conn = db.connect(db_path)
        try:
            barrier.wait()
            results.append(agent.handle_action(conn, "DRV006", {"type": "confirm_booking", "token": token},
                                               "tap-1", agents=c.f.agents))
        finally:
            conn.close()

    threads = [threading.Thread(target=f) for f in (yes, tap)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(results) == 2 and chat_bookings(booted) == 1


def test_confirm_tap_with_a_wrong_token_leaves_the_real_one(booted):
    c = armed(booted)
    token = c.r["pending_confirmation"]["token"]
    c.confirm("not-the-token")
    assert chat_bookings(booted) == 0 and "not valid" in c.last()
    assert chat_store(booted).peek_confirmation(c.r["thread_id"])["token"] == token
    c.confirm(token)
    assert chat_bookings(booted) == 1 and c.r["stage"] == "CONFIRMED"


# ------------------------------------------------------------------------------------------ rows, not an outbox

def test_every_turn_lands_in_chat_messages_with_its_columns(booted):
    c = Chat(booted, "DRV006")
    tid = c.r["thread_id"]
    c.say("Traffic after Shahpura. Reaching around 11:20.",
          x=dict(intent="REPORT_DELAY", arrival_time="11:20", approximate=True),
          ex=[check("SHP1006", "11:20", "LOW"), search("SHP1006", "11:20", "LOW"), finish("ASK_DRIVER", "latest_finish")])
    c.say("no time limit", x=dict(intent="REPORT_DELAY", no_finish_constraint=True),
          ex=[search("SHP1006", "11:20", "LOW", "none"), finish("OFFER_OPTIONS")])
    c.say("book option 1", x=dict(intent="BOOK", chosen_option_index=1))
    c.say("yes")
    got = rows_of(booted, tid)
    assert [(r["sender_type"], r["parsed_intent"]) for r in got] == [
        ("AGENT", None),
        ("DRIVER", "REPORT_DELAY"), ("AGENT", "ASK_LATEST_FINISH"),
        ("DRIVER", "REPORT_DELAY"), ("AGENT", "OFFER_OPTIONS"),
        ("DRIVER", "BOOK"), ("AGENT", "ARM_CONFIRMATION"),
        ("DRIVER", "AFFIRM"), ("AGENT", "BOOKED")]
    assert got[0]["sender_type"] == "AGENT" and got[0]["sender_reference"] == "setuhaul-agent"
    driver_rows = [r for r in got if r["sender_type"] == "DRIVER"]
    assert driver_rows[0]["extracted_eta_ts"] == "2026-08-04T11:20:00+05:30"
    assert all(r["external_message_id"] for r in driver_rows)
    assert all(r["message_ts"] == "2026-08-04T10:42:00+05:30" for r in got)
    assert all(r["is_duplicate"] == 0 for r in got)
    offer_msg = next(r for r in got if r["parsed_intent"] == "OFFER_OPTIONS")
    shown = [m for m in c.r["messages"] if m["kind"] == "options"]
    assert len(shown) == 1 and shown[0]["id"] == offer_msg["chat_message_id"] and shown[0]["options"]
    assert row(booted, "SELECT chat_message_id FROM offer_log WHERE offer_id=?",
               (shown[0]["offer_id"],))["chat_message_id"] == offer_msg["chat_message_id"]


def test_a_duplicate_is_a_flagged_row(booted):
    c = Chat(booted, "DRV006")
    c.say("Traffic after Shahpura, reaching 11:20", x=dict(intent="REPORT_DELAY", arrival_time="11:20"),
          ex=[check("SHP1006", "11:20", "HIGH"), search("SHP1006", "11:20", "HIGH"), finish("ASK_DRIVER", "latest_finish")])
    c.say("Traffic after  Shahpura,   reaching 11:20", cmid="again")
    dup = [r for r in rows_of(booted, c.r["thread_id"]) if r["is_duplicate"]]
    assert len(dup) == 1 and dup[0]["sender_type"] == "DRIVER" and dup[0]["external_message_id"] == "again"
    assert [m["text"] for m in c.r["messages"]].count("Traffic after Shahpura, reaching 11:20") == 1      # the UI never shows it


def test_a_coordinator_handoff_flags_the_driver_row_for_review(booted):
    c = Chat(booted, "DRV012")
    c.say("I want to talk to the coordinator", x=dict(intent="WANTS_HUMAN"),
          ex=[call_escalate("DRIVER_REQUEST"), finish("ESCALATED")])
    got = rows_of(booted, c.r["thread_id"])
    driver = next(r for r in got if r["sender_type"] == "DRIVER")
    assert (driver["parsed_intent"], driver["requires_human_review"]) == ("WANTS_HUMAN", 1)
    reply = got[-1]
    assert reply["sender_type"] == "AGENT" and reply["parsed_intent"] == "HANDOFF"
    assert [m["kind"] for m in c.r["messages"]][-1] == "handoff"


def test_reply_is_a_row_in_the_thread_with_the_driver_notified(booted):
    card = next(c for c in engine.list_cards(booted, "FAC-JAI-01") if c["kind"] == "NO_FEASIBLE_SLOT")
    engine.decide_card(booted, card["card_id"], action="reply", coordinator_id="COORD-JAI-1",
                       facility_id="FAC-JAI-01", text="Calling you in 5 minutes.")
    ops = [r for r in rows_of(booted, "THR005") if r["sender_type"] == "OPERATIONS"]
    assert [r["message_text"] for r in ops] == ["Calling you in 5 minutes."]
    assert ops[0]["sender_reference"] == "COORD-JAI-1"


def test_a_coordinator_reply_with_no_conversation_is_refused(booted):
    card = next(c for c in engine.list_cards(booted, "FAC-JAI-01") if c["kind"] == "NO_FEASIBLE_SLOT")
    booted.execute("UPDATE coordinator_cards SET shipment_id=NULL, escalation_id=NULL, payload_json='{}' "
                   "WHERE card_id=?", (card["card_id"],))
    out = engine.decide_card(booted, card["card_id"], action="reply", coordinator_id="COORD-JAI-1",
                             facility_id="FAC-JAI-01", text="Hello")
    assert out["status"] == "REFUSED" and "no driver conversation" in out["reason"]


def test_a_rolled_back_transaction_leaves_no_chat_row(booted):
    conversation(booted, "THR-CONV2", "DRV012", "SHP1012")
    with pytest.raises(RuntimeError):
        with db.txn(booted):
            assert engine.notify_driver(booted, "SHP1012", "never delivered")["channel"] == "CHAT"
            assert len(rows_of(booted, "THR-CONV2")) == 1                # in the open transaction ...
            raise RuntimeError("boom")
    assert rows_of(booted, "THR-CONV2") == []                            # ... and gone with it
    with db.txn(booted):
        engine.notify_driver(booted, "SHP1012", "delivered")
    assert [r["message_text"] for r in rows_of(booted, "THR-CONV2")] == ["delivered"]


def test_a_swap_that_rolls_back_notifies_nobody(booted, monkeypatch):
    res, cand = setup_swap(booted)
    conversation(booted, "THR-CRIT", "DRV014", "SHP1014")
    conversation(booted, "THR-HOLD", "DRV012", "SHP1012")

    def boom(*a, **k):
        raise sqlite3.IntegrityError("another booking landed")

    monkeypatch.setattr(engine, "_resolve_card", boom)
    out = engine.decide_card(booted, res["card"]["card_id"], action="approve_move", coordinator_id="COORD-JAI-1",
                             facility_id="FAC-JAI-01", candidate_slot_id="SLOT-JAI-018",
                             fingerprint=cand["fingerprint"])
    assert out["status"] == "REFUSED"
    assert rows_of(booted, "THR-CRIT") == [] and rows_of(booted, "THR-HOLD") == []


def test_a_committed_swap_notifies_both_drivers_once(booted):
    res, cand = setup_swap(booted)
    conversation(booted, "THR-CRIT", "DRV014", "SHP1014")
    conversation(booted, "THR-HOLD", "DRV012", "SHP1012")
    out = engine.decide_card(booted, res["card"]["card_id"], action="approve_move", coordinator_id="COORD-JAI-1",
                             facility_id="FAC-JAI-01", candidate_slot_id="SLOT-JAI-018",
                             fingerprint=cand["fingerprint"])
    assert out["status"] == "COMMITTED"
    assert len(rows_of(booted, "THR-CRIT")) == 1 and len(rows_of(booted, "THR-HOLD")) == 1


def test_a_booking_that_rolls_back_leaves_no_chat_row(booted, monkeypatch):
    """The coordinator rebook notifies the driver inside the card transaction; failing it later removes the row."""
    conversation(booted, "THR-CONV2", "DRV012", "SHP1012")
    with pytest.raises(RuntimeError):
        with engine._txn(booted):
            engine.notify_driver(booted, "SHP1012", "Your slot moved.")
            engine.record_event(booted, "x.test", None, {"text": "x"})
            raise RuntimeError("booking failed after the notice")
    assert rows_of(booted, "THR-CONV2") == []
    assert rows(booted, "SELECT 1 FROM event_log WHERE kind='x.test'") == []


def test_nothing_in_the_code_base_defers_a_chat_write(booted):
    for name in ("on_commit", "run_after_commit", "drop_after_commit", "Connection"):
        assert not hasattr(db, name), name


# ------------------------------------------------------------------------------------------ migration

OLD_DDL = """
CREATE TABLE conversations (
  thread_id   TEXT PRIMARY KEY REFERENCES chat_threads(thread_id),
  driver_id   TEXT NOT NULL REFERENCES drivers(driver_id),
  stage       TEXT NOT NULL,
  shipment_id TEXT,
  data_json   TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);
CREATE TABLE agent_message_meta (
  chat_message_id TEXT PRIMARY KEY REFERENCES chat_messages(chat_message_id),
  kind            TEXT NOT NULL,
  payload_json    TEXT NOT NULL
);
"""


def test_migration_is_idempotent_and_leaves_supplied_tables_alone(tmp_path: Path):
    path = tmp_path / "old.db"
    db.fresh_from_seed(path)
    conn = db.connect(path)
    conn.executescript(OLD_DDL)
    conn.execute("ALTER TABLE offer_log DROP COLUMN chat_message_id")      # a database from before this change
    conn.execute("INSERT INTO conversations VALUES ('THR002','DRV012','OFFERED','SHP1012','{}','2026-08-04T10:40:00')")
    watched = ("chat_threads", "chat_messages", "driver_exceptions")
    schema = {t: conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (t,)).fetchone()[0] for t in watched}
    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in watched}
    snapshot = [tuple(r) for r in conn.execute("SELECT * FROM chat_messages ORDER BY chat_message_id")]
    assert all(counts.values())
    db.migrate(conn)
    db.migrate(conn)                                                      # idempotent
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "conversations" not in names and "agent_message_meta" not in names and "conversation_state" in names
    assert "chat_message_id" in {r[1] for r in conn.execute("PRAGMA table_info(offer_log)")}
    assert {t: conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (t,)).fetchone()[0]
            for t in watched} == schema
    assert {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in watched} == counts
    assert [tuple(r) for r in conn.execute("SELECT * FROM chat_messages ORDER BY chat_message_id")] == snapshot
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def test_a_fresh_database_has_conversation_state_and_the_offer_link(conn):
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "conversation_state" in names and not ({"conversations", "agent_message_meta"} & names)
    cols = {r[1]: r for r in conn.execute("PRAGMA table_info(conversation_state)")}
    assert {"thread_id", "driver_id", "stage", "shipment_id", "data_json", "sweep_json", "pending_json",
            "updated_at"} <= set(cols)
    assert "chat_message_id" in {r[1] for r in conn.execute("PRAGMA table_info(offer_log)")}


def test_seeded_chat_rows_survive_a_whole_conversation_unchanged(booted):
    before = [tuple(r) for r in booted.execute("SELECT * FROM chat_messages WHERE thread_id LIKE 'THR0%' "
                                               "ORDER BY chat_message_id")]
    threads = [tuple(r) for r in booted.execute("SELECT thread_id, driver_id, shipment_id, opened_at, closed_at, "
                                                "thread_intent FROM chat_threads WHERE thread_id LIKE 'THR0%'")]
    c = armed(booted)
    c.confirm()
    assert [tuple(r) for r in booted.execute("SELECT * FROM chat_messages WHERE thread_id LIKE 'THR0%' "
                                             "ORDER BY chat_message_id")] == before
    assert [tuple(r) for r in booted.execute("SELECT thread_id, driver_id, shipment_id, opened_at, closed_at, "
                                             "thread_intent FROM chat_threads WHERE thread_id LIKE 'THR0%'")] == threads


def test_audit_sql_still_runs_on_the_seed():
    root = Path(__file__).resolve().parent.parent
    out = subprocess.run(["sqlite3", str(root / "data" / "seed.db")], stdin=(root / "sql" / "audit.sql").open(),
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and not out.stderr.strip()


# ------------------------------------------------------------------------------------------ server

def test_health_has_no_redis_field(client):  # noqa: F811
    body = client.get("/api/health").json()
    assert body["ok"] is True and "redis" not in body


def test_driver_routes_need_the_llm_key_and_nothing_else(client, monkeypatch):  # noqa: F811
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    sign_in(client, DRIVER)
    r = client.post("/api/driver/message", json={"text": "hi", "client_message_id": "c1"})
    assert r.status_code == 503 and "OPENROUTER_API_KEY" in r.json()["detail"]
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-used")
    assert client.get("/api/driver/state").status_code == 200


def test_reset_gives_a_fresh_chat(client):  # noqa: F811
    sign_in(client, COORD)
    with db.connection() as conn:
        conversation(conn, "THR-STALE", "DRV012", "SHP1012")
    assert client.post("/api/coord/reset").json()["ok"] is True
    with db.connection() as conn:
        assert row(conn, "SELECT COUNT(*) AS n FROM conversation_state WHERE thread_id='THR-STALE'")["n"] == 0
