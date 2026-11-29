"""Facility scheduler (CP-SAT): model, readout, approval transaction, triggers, HTTP. Clock frozen at 10:42."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from setuhaul import auth, clock, db, engine, scheduler, server, sim
from setuhaul.db import row, rows

FAC = "FAC-JAI-01"


def plan_of(conn: sqlite3.Connection, **kw) -> dict:
    return scheduler.propose_schedule(conn, FAC, **kw)


def line(plan: dict, sid: str) -> dict | None:
    return next((ln for ln in plan["sequence"] if ln["shipment_id"] == sid), None)


def appt_snapshot(conn: sqlite3.Connection) -> list[tuple]:
    return [tuple(r) for r in conn.execute("SELECT appointment_id, slot_id, appointment_status, is_current, "
                                           "cancellation_reason FROM appointments ORDER BY appointment_id")]


def open_replan_cards(conn: sqlite3.Connection) -> list[dict]:
    return rows(conn, "SELECT * FROM coordinator_cards WHERE kind='REPLAN_PROPOSAL' AND status='OPEN'")


def card_of(conn: sqlite3.Connection) -> dict:
    res = scheduler.propose_and_publish(conn, FAC, reason="test")
    assert res["card"] is not None
    return res["card"]


def decide(conn: sqlite3.Connection, card: dict, action: str = "approve_plan", move_ids=None) -> dict:
    return engine.decide_card(conn, card["card_id"], action=action, coordinator_id="COORD-JAI-1", facility_id=FAC,
                              move_ids=move_ids)


# ------------------------------------------------------------------------------------ model

def test_brief_scenario_early_late_unloading_critical(booted):
    plan = plan_of(booted)
    assert plan["solver"]["status"] == "OPTIMAL"
    # Unloading now: fixed, appointment untouched.
    l1002 = line(plan, "SHP1002")
    assert l1002["status"] == "FIXED" and "unloading" in l1002["reason"] and l1002["slot_id"] == "SLOT-JAI-015"
    assert {m["shipment_id"] for m in plan["moves"]}.isdisjoint({"SHP1002"})
    # Early truck in the yard (gate 08:20) and late truck (gate 09:25, after its 09:00 slot) both placed.
    l1003, l1004 = line(plan, "SHP1003"), line(plan, "SHP1004")
    assert l1003["status"] == "MOVE" and "08:20" in l1003["reason"]
    assert l1004["status"] == "MOVE" and "arrived 09:25" in l1004["reason"]
    assert {c["shipment_id"] for c in plan["call_to_dock"]} >= {"SHP1003", "SHP1004", "SHP1005"}
    # Critical 21 t truck on a 25 t dock.
    l1014 = line(plan, "SHP1014")
    dock = row(booted, "SELECT d.max_vehicle_weight_kg AS kg FROM appointment_slots s JOIN docks d USING(dock_id) "
                       "WHERE s.slot_id=?", (l1014["slot_id"],))
    assert dock["kg"] >= 25000
    # No two trucks share a slot.
    slots = [ln["slot_id"] for ln in plan["sequence"]]
    assert len(slots) == len(set(slots))
    # Every non-fixed assignment passes a fresh engine check (occupancy aside: the plan moves trucks together).
    for ln in plan["sequence"]:
        if ln["status"] == "FIXED":
            continue
        shp = engine.load_shipment(booted, ln["shipment_id"])
        chk = engine.check_slot(booted, shp, ln["slot_id"], engine.default_constraints(booted, shp),
                                ignore_occupancy=True)
        assert chk.ok, (ln, chk.reasons)
        assert ln["status"] == "KEEP" or not chk.needs_approval
    # Never worse than the bookings now, never worse than the dispatch rule.
    assert plan["plan"]["objective"] <= plan["baseline"]["objective"]
    assert plan["plan"]["objective"] <= plan["greedy"]["objective"]
    if plan["plan"]["objective"] == plan["greedy"]["objective"]:
        assert "same cost" in plan["comparison"]

    print("\n\nFacility scheduler on the seed (Jaipur DC, 10:42)")
    print(f"{'metric':<28}{'baseline':>10}{'greedy':>10}{'CP-SAT':>10}")
    for k in ("waiting_min", "priority_weighted_waiting", "missed_promises", "changes", "unplaced", "slots_used",
              "slots_open", "utilisation", "objective"):
        print(f"{k:<28}{plan['baseline'][k]:>10}{plan['greedy'][k]:>10}{plan['plan'][k]:>10}")
    s = plan["solver"]
    print(f"solver {s['status']} in {s['wall_ms']} ms, {s['variables']} pair variables, {s['jobs']} movable trucks")
    print(plan["comparison"])
    for ln in plan["sequence"]:
        print(f"  {ln['status']:<5} {ln['shipment_id']} {ln['priority']:<8} {ln['dock_code']} {ln['start_hhmm']}"
              f"  {ln['reason']}")


def test_d3_breakdown_truck_is_placed_with_reason(booted):
    plan = plan_of(booted)
    ln = line(plan, "SHP1005")
    assert ln is not None and ln["status"] == "MOVE" and ln["from_slot_id"] == "SLOT-JAI-030"
    assert "breakdown" in ln["reason"] and "13:00" in ln["reason"]
    assert ln["dock_code"] in ("D2", "D4")  # 20.5 t needs a 25 t dock


def test_deterministic(booted):
    a, b = plan_of(booted), plan_of(booted)
    assert a["sequence"] == b["sequence"] and a["plan_id"] == b["plan_id"] and a["plan"] == b["plan"]


def test_w_change_sensitivity(booted):
    changes = [plan_of(booted, weights={"w_change": w})["plan"]["changes"] for w in (0, 45, 100_000)]
    assert changes[0] >= changes[1] >= changes[2] == 0


def test_freeze_window(booted):
    plan = plan_of(booted)
    ln = line(plan, "SHP1009")  # D4 11:00 starts in 18 min
    assert ln["status"] == "FIXED" and "freeze" in ln["reason"]
    unfrozen = plan_of(booted, freeze_within_min=0)
    assert line(unfrozen, "SHP1009")["status"] != "FIXED"


def test_unplaceable_reefer_reported_not_fatal(booted):
    plan = plan_of(booted)
    miss = next(u for u in plan["unplaced"] if u["shipment_id"] == "SHP1015")
    assert any("reefer" in r for r in miss["reasons"])
    assert plan["solver"]["status"] == "OPTIMAL" and line(plan, "SHP1015") is None


def test_plan_hint_is_read_only(booted):
    before = appt_snapshot(booted)
    hint = scheduler.plan_hint(booted, "SHP1012")
    assert hint["placed"] and hint["slot_id"]
    assert scheduler.plan_hint(booted, "SHP1015")["placed"] is False
    assert scheduler.plan_hint(booted, "SHP1001") is None  # completed
    assert appt_snapshot(booted) == before


# ------------------------------------------------------------------------------------ approval

def test_approve_plan_commits_atomically(booted):
    card = card_of(booted)
    moves = card["payload"]["moves"]
    assert moves and card["payload"]["actions"][-1]["id"] == "approve_plan"
    assert set(card["payload"]["focus_slot_ids"]) >= {m["slot_id"] for m in moves}
    res = decide(booted, card)
    assert res["status"] == "COMMITTED", res
    for m in moves:
        cur = engine.load_shipment(booted, m["shipment_id"])["appointment"]
        assert cur["slot_id"] == m["slot_id"] and cur["status"] == "CONFIRMED"
        assert cur["booking_source"] == "SCHEDULING_TOOL"
        if m.get("from_appointment_id"):
            old = row(booted, "SELECT * FROM appointments WHERE appointment_id=?", (m["from_appointment_id"],))
            assert old["appointment_status"] == "CANCELLED" and old["is_current"] == 0
            assert old["cancellation_reason"] == "MOVED_BY_COORDINATOR"
            assert cur["replaced_appointment_id"] == m["from_appointment_id"]
        told = row(booted, "SELECT COUNT(*) AS n FROM event_log WHERE kind='chat.message' AND payload_json LIKE ?",
                   (f'%"shipment_id":"{m["shipment_id"]}"%coordinator%',))
        assert told["n"] >= 1
    assert row(booted, "SELECT status FROM coordinator_cards WHERE card_id=?", (card["card_id"],))["status"] == "RESOLVED"
    assert row(booted, "SELECT appointment_id FROM appointments WHERE appointment_id='APT1002'") is not None
    assert row(booted, "SELECT appointment_status FROM appointments WHERE appointment_id='APT1002'")[
        "appointment_status"] == "IN_PROGRESS"
    # The D3 breakdown card is settled by the plan.
    inv = row(booted, "SELECT status FROM coordinator_cards WHERE kind='BOOKING_INVALIDATED' AND shipment_id='SHP1005'")
    assert inv["status"] == "RESOLVED"
    kinds = {r["kind"] for r in rows(booted, "SELECT kind FROM event_log")}
    assert {"appointment.moved", "card.resolved"} <= kinds
    assert engine.integrity_report(booted)["ok"]


def test_subset_approval_moves_only_chosen(booted):
    card = card_of(booted)
    others = {m["shipment_id"]: engine.load_shipment(booted, m["shipment_id"])["appointment"]
              for m in card["payload"]["moves"] if m["shipment_id"] != "SHP1005"}
    res = decide(booted, card, move_ids=["SHP1005"])
    assert res["status"] == "COMMITTED" and len(res["appointments"]) == 1
    target = next(m for m in card["payload"]["moves"] if m["shipment_id"] == "SHP1005")["slot_id"]
    assert engine.load_shipment(booted, "SHP1005")["appointment"]["slot_id"] == target
    for sid, before in others.items():
        after = engine.load_shipment(booted, sid)["appointment"]
        assert (after or {}).get("appointment_id") == (before or {}).get("appointment_id")


def test_stale_fingerprint_refused_nothing_changed(booted):
    card = card_of(booted)
    m = next(x for x in card["payload"]["moves"] if x["shipment_id"] == "SHP1005")
    assert row(booted, "SELECT 1 AS x FROM appointments WHERE slot_id=? AND appointment_status IN "
                       "('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')", (m["slot_id"],)) is None
    # Another truck in the yard takes SHP1005's planned (free) slot through the normal booking path.
    shp = engine.load_shipment(booted, "SHP1004")
    assert engine.book_slot(booted, shipment_id="SHP1004", slot_id=m["slot_id"],
                            cons=engine.default_constraints(booted, shp))["status"] == "BOOKED"
    before = appt_snapshot(booted)
    res = decide(booted, card)
    assert res["status"] == "REFUSED_STALE"
    assert f"{m['dock_code']} {m['start_hhmm']}, planned for SHP1005, is now held by SHP1004" in res["reason"]
    assert appt_snapshot(booted) == before
    assert res["card"]["status"] == "OPEN" and res["card"]["payload"]["last_refusal"] == res["reason"]
    assert len(open_replan_cards(booted)) == 1


def test_hard_check_failure_rolls_back_everything(booted):
    card = card_of(booted)
    m = next(x for x in card["payload"]["moves"] if x["shipment_id"] == "SHP1016")  # D6 12:30
    booted.execute("INSERT INTO dock_status_events(dock_event_id, dock_id, event_type, event_start_ts, event_end_ts, "
                   "reason, created_at) VALUES ('DEVT-T1','DOCK-JAI-D6','BREAKDOWN',?,?, 'Test fault', ?)",
                   ("2026-08-04T12:00:00+05:30", "2026-08-04T16:00:00+05:30", clock.iso(clock.now())))
    before = appt_snapshot(booted)
    res = decide(booted, card)
    assert res["status"] == "REFUSED" and "SHP1016" in res["reason"] and m["dock_code"] in res["reason"]
    assert appt_snapshot(booted) == before
    assert row(booted, "SELECT status FROM coordinator_cards WHERE card_id=?", (card["card_id"],))["status"] == "OPEN"


def test_fixed_truck_never_moves_even_if_payload_says_so(booted):
    card = card_of(booted)
    payload = card["payload"]
    fake = {"move_id": "SHP1002", "shipment_id": "SHP1002", "status": "MOVE", "slot_id": "SLOT-JAI-008",
            "dock_code": "D1", "start_hhmm": "15:00", "end_hhmm": "16:00", "from_appointment_id": "APT1002",
            "from_dock_code": "D2", "from_hhmm": "08:00",
            "fingerprint": scheduler._fingerprint(booted, "SHP1002", "SLOT-JAI-008")}
    payload["moves"].append(fake)
    booted.execute("UPDATE coordinator_cards SET payload_json=? WHERE card_id=?", (json.dumps(payload), card["card_id"]))
    before = appt_snapshot(booted)
    res = decide(booted, engine._get_card(booted, card["card_id"]), move_ids=["SHP1002"])
    assert res["status"] == "REFUSED" and "SHP1002" in res["reason"] and "fixed" in res["reason"]
    assert appt_snapshot(booted) == before


def test_ttl_expiry_refused_stale(booted):
    card = card_of(booted)
    before = appt_snapshot(booted)
    clock.set_now(clock.now() + timedelta(minutes=16), frozen=True)
    res = decide(booted, card)
    assert res["status"] == "REFUSED_STALE" and "10:42" in res["reason"]
    assert appt_snapshot(booted) == before
    assert res["card"]["payload"]["as_of_hhmm"] == "10:58"


def test_discard_resolves(booted):
    card = card_of(booted)
    before = appt_snapshot(booted)
    assert decide(booted, card, action="discard")["status"] == "COMMITTED"
    assert appt_snapshot(booted) == before and not open_replan_cards(booted)


# ------------------------------------------------------------------------------------ cards and triggers

def test_card_dedupe_and_no_card_without_gain(booted):
    a = card_of(booted)
    b = card_of(booted)
    assert a["card_id"] == b["card_id"] and len(open_replan_cards(booted)) == 1
    assert decide(booted, b)["status"] == "COMMITTED"
    again = scheduler.propose_and_publish(booted, FAC, reason="test")
    assert again["card"] is None and again["note"].startswith("Current schedule is already the best found")
    assert not open_replan_cards(booted)
    assert scheduler.latest_plan(booted, FAC)["plan_id"] == again["plan_id"]


def test_ticker_debounce_opens_one_card(booted):
    t0 = clock.now()
    assert scheduler.ticker_step(booted, FAC) is None  # first pass only records where it is
    booted.execute("INSERT INTO dock_status_events(dock_event_id, dock_id, event_type, event_start_ts, event_end_ts, "
                   "reason, created_at) VALUES ('DEVT-T2','DOCK-JAI-D4','BREAKDOWN',?,?, 'Test fault', ?)",
                   ("2026-08-04T13:00:00+05:30", "2026-08-04T15:00:00+05:30", clock.iso(t0)))
    engine.detect_invalidated(booted, FAC)
    assert scheduler.ticker_step(booted, FAC) is None  # dirty, waiting for quiet
    clock.set_now(t0 + timedelta(seconds=30), frozen=True)
    assert scheduler.ticker_step(booted, FAC) is None
    clock.set_now(t0 + timedelta(seconds=61), frozen=True)
    res = scheduler.ticker_step(booted, FAC)
    assert res is not None and res["card"] is not None
    assert len(open_replan_cards(booted)) == 1
    for s in (90, 200, 400):
        clock.set_now(t0 + timedelta(seconds=s), frozen=True)
        assert scheduler.ticker_step(booted, FAC) is None
    # A later disruption refreshes the same card instead of stacking another.
    engine.cancel_appointment(booted, "APT1020", "CANCELLED_BY_DRIVER")
    clock.set_now(t0 + timedelta(seconds=401), frozen=True)
    assert scheduler.ticker_step(booted, FAC) is None
    clock.set_now(t0 + timedelta(seconds=470), frozen=True)
    res = scheduler.ticker_step(booted, FAC)
    assert res is not None and res["card"]["card_id"] == open_replan_cards(booted)[0]["card_id"]
    assert len(open_replan_cards(booted)) == 1


def test_eta_burst_marks_dirty(booted):
    t0 = clock.now()
    scheduler.ticker_step(booted, FAC)
    for i, sid in enumerate(("SHP1012", "SHP1013", "SHP1018")):
        booted.execute("INSERT INTO eta_updates(eta_update_id, shipment_id, source_type, declared_eta_ts, "
                       "confidence_code, created_at) VALUES (?,?,?,?,?,?)",
                       (f"ETA-T{i}", sid, "DRIVER_DECLARED", "2026-08-04T12:30:00+05:30", "HIGH", clock.iso(t0)))
    scheduler.ticker_step(booted, FAC)
    assert scheduler._meta_get(booted, f"scheduler.watch.{FAC}")["dirty_since"] == clock.iso(t0)


def test_cards_table_migration_adds_replan_kind(tmp_path: Path):
    path = tmp_path / "old.db"
    db.fresh_from_seed(path)
    with db.connection(path) as c:
        sql = row(c, "SELECT sql FROM sqlite_master WHERE name='coordinator_cards'")["sql"]
        c.execute("DROP TABLE coordinator_cards")
        c.execute(sql.replace(",'REPLAN_PROPOSAL'", ""))
        db.migrate(c)
        assert "'REPLAN_PROPOSAL'" in row(c, "SELECT sql FROM sqlite_master WHERE name='coordinator_cards'")["sql"]


def test_cards_table_migration_drops_critical_swap_rows_and_kind(tmp_path: Path):
    """CRITICAL_SWAP is retired: its rows are deleted and the CHECK is rebuilt without it (idempotent)."""
    path = tmp_path / "old.db"
    db.fresh_from_seed(path)
    ins = ("INSERT INTO coordinator_cards(card_id, slip_no, kind, priority_code, facility_id, title, payload_json, "
           "status, created_at) VALUES (?,?,?,'HIGH','FAC-JAI-01','t','{}','OPEN','2026-08-04T10:00:00+05:30')")
    with db.connection(path) as c:
        sql = row(c, "SELECT sql FROM sqlite_master WHERE name='coordinator_cards'")["sql"]
        c.execute("DROP TABLE coordinator_cards")
        c.execute(sql.replace("CHECK (kind IN ('NO_FEASIBLE_SLOT'", "CHECK (kind IN ('CRITICAL_SWAP','NO_FEASIBLE_SLOT'"))
        c.execute(ins, ("CARD-SW1", "SH-0301", "CRITICAL_SWAP"))
        c.execute(ins, ("CARD-KEEP", "SH-0302", "DRIVER_REQUEST"))
        assert "'CRITICAL_SWAP'" in row(c, "SELECT sql FROM sqlite_master WHERE name='coordinator_cards'")["sql"]
        db.migrate(c)
        db.migrate(c)                                                   # idempotent
        assert "CRITICAL_SWAP" not in row(c, "SELECT sql FROM sqlite_master WHERE name='coordinator_cards'")["sql"]
        assert [r["card_id"] for r in rows(c, "SELECT card_id FROM coordinator_cards")] == ["CARD-KEEP"]
        assert "CRITICAL_SWAP" not in db.CARD_KINDS
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(ins, ("CARD-SW2", "SH-0303", "CRITICAL_SWAP"))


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
    code = client.post("/api/auth/otp/request", json={"phone": phone}).json()["demo_code"]
    assert client.post("/api/auth/otp/verify", json={"phone": phone, "code": code}).status_code == 200
    client.headers["X-CSRF-Token"] = client.cookies.get("sh_csrf")


def test_http_propose_latest_decide_scoped(client):
    sign_in(client, "9000010006")  # driver
    assert client.post("/api/coord/schedule/propose").status_code == 403
    assert client.get("/api/coord/schedule/latest").status_code == 403
    client.post("/api/auth/logout")

    sign_in(client, "9000020001")  # Jaipur coordinator
    assert client.get("/api/coord/schedule/latest").json() is None
    body = client.post("/api/coord/schedule/propose").json()
    assert body["facility_id"] == FAC and body["card"]["kind"] == "REPLAN_PROPOSAL" and body["moves"]
    assert client.get("/api/coord/schedule/latest").json()["plan_id"] == body["plan_id"]
    cards = client.get("/api/coord/cards").json()["cards"]
    assert any(c["kind"] == "REPLAN_PROPOSAL" and c["status"] == "OPEN" for c in cards)
    card_id = body["card"]["card_id"]
    client.post("/api/auth/logout")

    sign_in(client, "9000020002")  # Gurugram coordinator: other facility
    other = client.get("/api/coord/schedule/latest").json()
    assert other is None or other["facility_id"] == "FAC-GGN-01"
    r = client.post(f"/api/coord/cards/{card_id}/decide", json={"action": "approve_plan"})
    assert r.status_code == 403
    client.post("/api/auth/logout")

    sign_in(client, "9000020001")
    r = client.post(f"/api/coord/cards/{card_id}/decide", json={"action": "approve_plan", "move_ids": ["SHP1005"]})
    assert r.status_code == 200 and r.json()["status"] == "COMMITTED"
    with db.connection(db.work_db_path()) as c:
        assert engine.integrity_report(c)["ok"]
