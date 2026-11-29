"""Coordinator "Book for driver": books through book_slot (MANUAL_OVERRIDE), relaxes only the driver's finish-by."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from setuhaul import auth, clock, db, engine, server, sim
from setuhaul.agents import tools
from setuhaul.chat.store import store as chat_store
from setuhaul.db import row, rows
from setuhaul.engine import Constraints

FAC = "FAC-JAI-01"
# SHP1012 (NORMAL, 45 min unload) ready 10:50, must finish by 12:20: only D1/D2 11:00 fit; D2 12:00 ends 13:00.
FIN = Constraints(eta=clock.parse("2026-08-04T10:50:00+05:30"), source="DRIVER_DECLARED",
                  latest_finish=clock.parse("2026-08-04T12:20:00+05:30"))
LATE_SLOT = "SLOT-JAI-019"        # D2 12:00-13:00: only AFTER_LATEST_FINISH rejects it
NEEDS_APPROVAL = "SLOT-JAI-028"   # D2 21:00: after the last new start (RULE005)


def open_card(conn: sqlite3.Connection, sid: str = "SHP1012", kind: str = "NO_FEASIBLE_SLOT",
              cons: Constraints = FIN, thread: str | None = "THR002") -> dict:
    drv = engine.load_shipment(conn, sid)["driver_id"]
    return engine.escalate(conn, reason_code="DRIVER_REQUEST", shipment_id=sid, driver_id=drv, thread_id=thread,
                           cons=cons, search=None, summary="Test.", transcript=None, suggested_action=None,
                           card_kind=kind)["card"]


def book(conn, card_id, slot_id, ignore_finish=False, fac=FAC):
    return engine.decide_card(conn, card_id, action="book_for_driver", coordinator_id="COORD-JAI-1",
                              facility_id=fac, slot_id=slot_id, ignore_finish=ignore_finish)


def appts(conn, sid="SHP1012"):
    return rows(conn, "SELECT slot_id, appointment_status, booking_source FROM appointments WHERE shipment_id=? "
                      "AND is_current=1", (sid,))


def test_card_carries_fresh_book_options_and_action(booted):
    card = open_card(booted)
    ids = [o["slot_id"] for o in card["payload"]["book_options"]]
    assert set(ids) == {"SLOT-JAI-004", "SLOT-JAI-018"}
    assert {"book_for_driver"} <= {a["id"] for a in card["payload"]["actions"]}
    o = card["payload"]["book_options"][0]
    assert {"slot_id", "dock_code", "start_hhmm", "end_hhmm", "needs_approval", "flags"} <= set(o)
    wide = engine.book_options(booted, card, ignore_finish=True)["options"]
    assert LATE_SLOT in {x["slot_id"] for x in wide} and len(wide) > len(ids)


def test_safety_card_has_no_booking(booted):
    card = open_card(booted, kind="SAFETY")
    assert "book_options" not in card["payload"]
    assert "book_for_driver" not in {a["id"] for a in card["payload"]["actions"]}
    out = book(booted, card["card_id"], "SLOT-JAI-004")
    assert out["status"] == "REFUSED" and not appts(booted)


def test_books_notifies_driver_confirms_conversation_and_resolves(booted):
    booted.execute("INSERT INTO conversation_state(thread_id, driver_id, stage, shipment_id, data_json, updated_at) "
                   "VALUES ('THR002','DRV012','ESCALATED','SHP1012','{}','2026-08-04T10:40:00+05:30')")
    booted.commit()
    card = open_card(booted)
    out = book(booted, card["card_id"], "SLOT-JAI-004")
    assert out["status"] == "COMMITTED", out
    a = appts(booted)
    assert [(x["slot_id"], x["appointment_status"], x["booking_source"]) for x in a] == [
        ("SLOT-JAI-004", "CONFIRMED", "MANUAL_OVERRIDE")]
    msgs = chat_store(booted).messages("THR002")
    assert msgs[-1].text == "The coordinator booked you on D1 11:00–12:00."
    assert chat_store(booted).load("THR002").stage == "CONFIRMED"
    done = row(booted, "SELECT status, resolution FROM coordinator_cards WHERE card_id=?", (card["card_id"],))
    assert done["status"] == "RESOLVED" and done["resolution"] == "COORD-JAI-1 booked SHP1012 on D1 11:00"
    assert row(booted, "SELECT 1 AS x FROM event_log WHERE kind='appointment.booked'")
    again = book(booted, card["card_id"], "SLOT-JAI-004")           # double click: nothing more happens
    assert again["status"] == "REFUSED" and len(appts(booted)) == 1


def test_ignore_finish_books_a_slot_after_the_finish_by(booted):
    card = open_card(booted)
    refused = book(booted, card["card_id"], LATE_SLOT)
    assert refused["status"] == "REFUSED" and not appts(booted)
    out = book(booted, card["card_id"], LATE_SLOT, ignore_finish=True)
    assert out["status"] == "COMMITTED" and appts(booted)[0]["slot_id"] == LATE_SLOT
    msg = row(booted, "SELECT message_body FROM operational_messages WHERE shipment_id='SHP1012' "
                      "ORDER BY sent_at DESC LIMIT 1")["message_body"]
    assert msg.endswith("(finish time agreed with the coordinator)") and "D2 12:00–13:00" in msg


@pytest.mark.parametrize("slot_id", ["SLOT-JAI-057", "SLOT-JAI-032", NEEDS_APPROVAL])
def test_ignore_finish_never_relaxes_hard_checks(booted, slot_id):
    """057: reefer dock for a standard load; 032: dock event; 028: after the last new start (needs approval)."""
    card = open_card(booted)
    out = book(booted, card["card_id"], slot_id, ignore_finish=True)
    assert out["status"] == "REFUSED" and not appts(booted)
    assert row(booted, "SELECT status FROM coordinator_cards WHERE card_id=?", (card["card_id"],))["status"] == "OPEN"
    assert not row(booted, "SELECT 1 AS x FROM appointments WHERE shipment_id='SHP1012' AND "
                           "appointment_status='PENDING_CONFIRMATION'")


def test_weight_limit_is_never_relaxed(booted):
    card = open_card(booted, sid="SHP1014", kind="DRIVER_REQUEST",
                     cons=Constraints(eta=clock.parse("2026-08-04T10:50:00+05:30"), source="DRIVER_DECLARED"),
                     thread="THR004")
    out = book(booted, card["card_id"], "SLOT-JAI-004", ignore_finish=True)   # 21 t on a lighter dock
    assert out["status"] == "REFUSED" and not appts(booted, "SHP1014")


def test_slot_taken_in_between_refuses_with_fresh_options(booted):
    card = open_card(booted)
    cons = Constraints(eta=clock.parse("2026-08-04T10:50:00+05:30"), source="DRIVER_DECLARED")
    assert engine.book_slot(booted, shipment_id="SHP1013", slot_id="SLOT-JAI-004", cons=cons)["status"] == "BOOKED"
    out = book(booted, card["card_id"], "SLOT-JAI-004")
    assert out["status"] == "REFUSED" and "SLOT-JAI-004" not in {o["slot_id"] for o in out["book_options"]}
    assert "SLOT-JAI-018" in {o["slot_id"] for o in out["book_options"]}
    assert not appts(booted)
    ok = book(booted, card["card_id"], "SLOT-JAI-018")                      # a refusal is not remembered
    assert ok["status"] == "COMMITTED"


def test_other_facility_coordinator_is_forbidden(booted):
    card = open_card(booted)
    out = book(booted, card["card_id"], "SLOT-JAI-004", fac="FAC-GGN-01")
    assert out["status"] == "FORBIDDEN" and not appts(booted)


def test_agent_has_no_booking_tool():
    assert tools.TOOL_NAMES == ("get_driver_context", "get_shipment", "check_current_slot", "search_options",
                                "get_booking_status", "facility_plan_hint", "escalate")
    assert not [n for n in tools.TOOL_NAMES + tools.COORDINATOR_TOOLS if "book" in n and n != "get_booking_status"]


# ------------------------------------------------------------------------------------ HTTP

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


def sign_in(client: TestClient, phone: str) -> None:
    r = client.post("/api/auth/otp/request", json={"phone": phone})
    r = client.post("/api/auth/otp/verify", json={"phone": phone, "code": r.json()["demo_code"]})
    assert r.status_code == 200, r.text
    client.headers["X-CSRF-Token"] = client.cookies.get("sh_csrf")


def _card(client_db_conn=None) -> str:
    with db.connection() as conn:
        return open_card(conn)["card_id"]


def test_http_book_options_and_decide(client):
    sign_in(client, "9000020001")
    cid = _card()
    r = client.get(f"/api/coord/cards/{cid}/book-options")
    assert r.status_code == 200 and {o["slot_id"] for o in r.json()["options"]} == {"SLOT-JAI-004", "SLOT-JAI-018"}
    wide = client.get(f"/api/coord/cards/{cid}/book-options?ignore_finish=1").json()
    assert LATE_SLOT in {o["slot_id"] for o in wide["options"]} and wide["ignore_finish"] is True
    r = client.post(f"/api/coord/cards/{cid}/decide", json={"action": "book_for_driver", "slot_id": LATE_SLOT})
    assert r.json()["status"] == "REFUSED"
    r = client.post(f"/api/coord/cards/{cid}/decide",
                    json={"action": "book_for_driver", "slot_id": LATE_SLOT, "ignore_finish": True})
    assert r.json()["status"] == "COMMITTED"
    assert client.get(f"/api/coord/cards/{cid}/book-options").status_code == 409     # resolved


def test_http_other_facility_and_driver_are_refused(client):
    cid = _card()
    sign_in(client, "9000020002")                                                    # Gurugram coordinator
    assert client.get(f"/api/coord/cards/{cid}/book-options").status_code == 403
    r = client.post(f"/api/coord/cards/{cid}/decide", json={"action": "book_for_driver", "slot_id": "SLOT-JAI-004"})
    assert r.status_code == 403
    client.cookies.clear()
    sign_in(client, "9000010006")                                                    # a driver
    assert client.get(f"/api/coord/cards/{cid}/book-options").status_code == 403
    r = client.post(f"/api/coord/cards/{cid}/decide", json={"action": "book_for_driver", "slot_id": "SLOT-JAI-004"})
    assert r.status_code == 403
    with db.connection() as conn:
        assert not appts(conn)
