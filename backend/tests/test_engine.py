from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import yaml

from setuhaul import clock, engine, rules
from setuhaul.chat.store import ConvState, store as chat_store
from setuhaul.db import row, rows
from setuhaul.engine import Constraints

T = clock.parse


def shp(conn: sqlite3.Connection, sid: str) -> dict:
    s = engine.load_shipment(conn, sid)
    assert s is not None
    return s


def cons_for(conn: sqlite3.Connection, sid: str) -> Constraints:
    return engine.default_constraints(conn, shp(conn, sid))


def codes(conn: sqlite3.Connection, sid: str, slot_id: str, cons: Constraints | None = None) -> set[str]:
    return engine.check_slot(conn, shp(conn, sid), slot_id, cons or cons_for(conn, sid)).codes


def appt(conn: sqlite3.Connection, appointment_id: str) -> dict:
    a = row(conn, "SELECT * FROM appointments WHERE appointment_id=?", (appointment_id,))
    assert a is not None
    return a


def events(conn: sqlite3.Connection, kind: str) -> list[dict]:
    return rows(conn, "SELECT * FROM event_log WHERE kind=? ORDER BY event_id", (kind,))


# ------------------------------------------------------------------ ETA and shipment loading

def test_effective_eta_precedence(conn):
    s = shp(conn, "SHP1006")
    assert (s["eta_hhmm"], s["eta_source"], s["eta_confidence"]) == ("11:20", "DRIVER_DECLARED", "HIGH")
    conn.execute("INSERT INTO eta_updates(eta_update_id, shipment_id, source_type, declared_eta_ts, confidence_code, "
                 "created_at) VALUES ('ETA-T1','SHP1006','OPERATIONS_OVERRIDE','2026-08-04T11:40:00+05:30','MEDIUM',"
                 "'2026-08-04T09:00:00+05:30')")
    s = shp(conn, "SHP1006")
    assert (s["eta_hhmm"], s["eta_source"]) == ("11:40", "OPERATIONS_OVERRIDE")  # older but higher precedence
    gate = shp(conn, "SHP1004")
    assert (gate["eta_hhmm"], gate["eta_source"]) == ("09:25", "GATE_CHECKIN")
    plan = shp(conn, "SHP1009")
    assert (plan["eta_hhmm"], plan["eta_source"]) == ("10:45", "ORIGINAL_PLAN")


def test_driver_shipments_and_default_constraints(conn):
    assert [s["shipment_id"] for s in engine.driver_shipments(conn, "DRV004")] == ["SHP1004", "SHP1020"]
    assert engine.driver_shipments(conn, "DRV008") == []
    assert len(engine.driver_shipments(conn, "DRV008", include_inactive=True)) == 2
    c = cons_for(conn, "SHP1012")
    assert clock.hhmm(c.eta) == "11:10" and c.latest_finish is not None and clock.hhmm(c.latest_finish) == "13:30"
    assert Constraints.from_json(c.to_json()) == c


# ------------------------------------------------------------------ reason codes

def test_reefer_required(conn):
    res = engine.check_slot(conn, shp(conn, "SHP1010"), "SLOT-JAI-006", cons_for(conn, "SHP1010"))
    assert "REEFER_REQUIRED" in res.codes and "DOCK_TYPE_MISMATCH" not in res.codes
    reefer = next(r for r in res.reasons if r["code"] == "REEFER_REQUIRED")
    assert reefer["rule_id"] == "RULE003" and "RULE" not in reefer["text"]


def test_heavy_required(conn):
    res = engine.check_slot(conn, shp(conn, "SHP1016"), "SLOT-JAI-006", cons_for(conn, "SHP1016"))
    assert {"HEAVY_REQUIRED", "WEIGHT_OVER_DOCK_LIMIT"} <= res.codes
    assert codes(conn, "SHP1016", "SLOT-JAI-075") == set()  # D6 14:00 heavy bay fits


def test_weight_over_dock_limit(conn):
    res = engine.check_slot(conn, shp(conn, "SHP1014"), "SLOT-JAI-006", cons_for(conn, "SHP1014"))
    assert res.codes == {"WEIGHT_OVER_DOCK_LIMIT"}
    assert res.reasons[0]["text"] == "21,000 kg is over D1's 20,000 kg limit."


def test_dock_event_reads_events_not_slot_status(conn):
    # D3 09:00 is OPEN in appointment_slots but DEVT001 breakdown starts 09:15.
    early = Constraints(eta=T("2026-08-04T08:00:00+05:30"))
    res = engine.check_slot(conn, shp(conn, "SHP1012"), "SLOT-JAI-030", early,
                            now=T("2026-08-04T08:30:00+05:30"), ignore_occupancy=True)
    assert res.codes == {"DOCK_EVENT"} and res.reasons[0]["event_id"] == "DEVT001"
    res = engine.check_slot(conn, shp(conn, "SHP1015"), "SLOT-JAI-067", cons_for(conn, "SHP1015"))
    assert {"DOCK_EVENT", "SLOT_NOT_OPEN"} <= res.codes
    assert any(r.get("event_id") == "DEVT002" for r in res.reasons)


def test_capacity_reduction_is_a_warning(conn):
    early = Constraints(eta=T("2026-08-04T07:00:00+05:30"))
    res = engine.check_slot(conn, shp(conn, "SHP1012"), "SLOT-JAI-015", early,
                            now=T("2026-08-04T07:00:00+05:30"), ignore_occupancy=True)
    assert res.ok and [w["code"] for w in res.warnings] == ["CAPACITY_REDUCTION"]


def test_after_last_start_needs_approval(conn):
    res = engine.check_slot(conn, shp(conn, "SHP1012"), "SLOT-JAI-014", Constraints(eta=T("2026-08-04T11:10:00+05:30")))
    assert res.ok and res.needs_approval and res.approval_rule_id == "RULE005"
    assert "RULE" not in (res.approval_reason or "")
    assert not engine.check_slot(conn, shp(conn, "SHP1012"), "SLOT-JAI-013",
                                 Constraints(eta=T("2026-08-04T11:10:00+05:30"))).needs_approval


def test_before_eta_with_confidence_buffer(conn):
    assert "BEFORE_ETA" in codes(conn, "SHP1006", "SLOT-JAI-004")  # D1 11:00 vs ETA 11:20
    low = Constraints(eta=T("2026-08-04T11:00:00+05:30"), confidence="LOW")
    res = engine.check_slot(conn, shp(conn, "SHP1013"), "SLOT-JAI-004", low, ignore_occupancy=True)
    assert "BEFORE_ETA" in res.codes and "11:30" in res.reasons[0]["text"]
    high = Constraints(eta=T("2026-08-04T11:00:00+05:30"), confidence="HIGH")
    assert "BEFORE_ETA" not in engine.check_slot(conn, shp(conn, "SHP1013"), "SLOT-JAI-004", high).codes


def test_after_latest_finish(conn):
    res = engine.check_slot(conn, shp(conn, "SHP1012"), "SLOT-JAI-006", cons_for(conn, "SHP1012"))
    assert res.codes == {"AFTER_LATEST_FINISH"} and "13:45" in res.reasons[0]["text"]


def test_occupied_slot_started_and_physical_subset(conn):
    res = engine.check_slot(conn, shp(conn, "SHP1012"), "SLOT-JAI-005", cons_for(conn, "SHP1012"))
    assert res.codes == {"OCCUPIED"} and res.physical == []
    assert "SLOT_STARTED" in codes(conn, "SHP1012", "SLOT-JAI-003")
    assert "FACILITY_MISMATCH" in codes(conn, "SHP1021", "SLOT-JAI-006")


def test_outside_hours_and_inactive_dock(conn):
    conn.execute("UPDATE facilities SET close_time='21:00' WHERE facility_id='FAC-JAI-01'")
    assert "OUTSIDE_FACILITY_HOURS" in codes(conn, "SHP1016", "SLOT-JAI-079")  # D6 20:00-21:30
    conn.execute("UPDATE docks SET dock_status='OUT_OF_SERVICE' WHERE dock_id='DOCK-JAI-D1'")
    assert "DOCK_INACTIVE" in codes(conn, "SHP1012", "SLOT-JAI-004")


# ------------------------------------------------------------------ ranking

def test_ranking_stable_and_breakdown_sums(conn):
    c = cons_for(conn, "SHP1013")
    a = engine.search_options(conn, "SHP1013", c, limit=0)
    b = engine.search_options(conn, "SHP1013", c, limit=0)
    assert [o["slot_id"] for o in a["options"]] == [o["slot_id"] for o in b["options"]]
    assert len(a["options"]) > 3
    keys = [(o["score"], o["start"], o["dock_code"]) for o in a["options"]]
    assert keys == sorted(keys)
    for o in a["options"]:
        assert round(sum(x["value"] for x in o["breakdown"]), 2) == o["score"] and o["why"]
    rejected_ids = {r["slot_id"] for r in a["rejected"]}
    assert not rejected_ids & {o["slot_id"] for o in a["options"]}
    assert all(r["reasons"] for r in a["rejected"])
    assert len(engine.search_options(conn, "SHP1013", c)["options"]) == rules.weights()["max_options"]


def test_weights_change_order(conn, tmp_path: Path, monkeypatch):
    # SHP1006 (7.8 t): D4 12:00 wins on waiting time; a heavy penalty for using a 25 t dock
    # for a light load pushes it behind the 20 t docks at 13:00.
    c = cons_for(conn, "SHP1006")
    base = engine.search_options(conn, "SHP1006", c, limit=0)["options"]
    assert (base[0]["dock_code"], base[0]["start_hhmm"]) == ("D4", "12:00")
    w = rules.weights()
    custom = {**w, "ranking": {**w["ranking"], "w_keep_big_dock": 500}}
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(custom))
    monkeypatch.setenv("SETUHAUL_RULES_YAML", str(path))
    flipped = engine.search_options(conn, "SHP1006", c, limit=0)["options"]
    assert flipped[0]["dock_code"] in ("D1", "D3")
    assert [o["slot_id"] for o in flipped] != [o["slot_id"] for o in base]


def test_search_skips_current_slot(conn):
    c = Constraints(eta=T("2026-08-04T10:50:00+05:30"))
    opts = engine.search_options(conn, "SHP1006", c, limit=0)
    assert "SLOT-JAI-045" not in {o["slot_id"] for o in opts["options"]} | {r["slot_id"] for r in opts["rejected"]}


# ------------------------------------------------------------------ booking

def test_book_happy_path(booted):
    c = cons_for(booted, "SHP1012")
    top = engine.search_options(booted, "SHP1012", c)["options"][0]
    res = engine.book_slot(booted, shipment_id="SHP1012", slot_id=top["slot_id"], cons=c, actor_driver_id="DRV012")
    assert res["status"] == "BOOKED" and res["slot"]["slot_id"] == top["slot_id"]
    a = appt(booted, res["appointment_id"])
    assert (a["appointment_status"], a["is_current"], a["booking_source"]) == ("CONFIRMED", 1, "DRIVER_CHAT")
    assert a["appointment_id"].startswith("APT") and len(a["appointment_id"]) == 11
    assert events(booted, "appointment.booked")[-1]["payload_json"].count(res["appointment_id"]) == 1
    assert engine.integrity_report(booted)["ok"]
    again = engine.book_slot(booted, shipment_id="SHP1012", slot_id=top["slot_id"], cons=c)
    assert again["status"] == "ALREADY_BOOKED"


def test_reschedule_cancels_old_in_same_transaction(conn):
    c = cons_for(conn, "SHP1006")
    res = engine.book_slot(conn, shipment_id="SHP1006", slot_id="SLOT-JAI-047", cons=c)
    assert res["status"] == "BOOKED" and res["replaced_appointment_id"] == "APT1006"
    old = appt(conn, "APT1006")
    assert (old["appointment_status"], old["is_current"], old["cancellation_reason"]) == \
        ("CANCELLED", 0, "RESCHEDULED_BY_DRIVER")
    assert appt(conn, res["appointment_id"])["replaced_appointment_id"] == "APT1006"


def test_slot_taken_returns_alternatives(booted):
    c12, c13 = cons_for(booted, "SHP1012"), cons_for(booted, "SHP1013")
    first = engine.book_slot(booted, shipment_id="SHP1012", slot_id="SLOT-JAI-047", cons=c12)
    assert first["status"] == "BOOKED"
    second = engine.book_slot(booted, shipment_id="SHP1013", slot_id="SLOT-JAI-047", cons=c13)
    assert second["status"] == "SLOT_TAKEN"
    assert second["summary"] == "D4 at 12:00 was booked by another truck a moment ago."
    assert 0 < len(second["alternatives"]) <= rules.weights()["alternatives_on_taken"]
    assert "SLOT-JAI-047" not in {o["slot_id"] for o in second["alternatives"]}


def test_infeasible_returns_reasons(conn):
    res = engine.book_slot(conn, shipment_id="SHP1014", slot_id="SLOT-JAI-006", cons=cons_for(conn, "SHP1014"))
    assert res["status"] == "INFEASIBLE" and res["reasons"][0]["code"] == "WEIGHT_OVER_DOCK_LIMIT"


def test_unique_index_is_second_line_and_rollback_restores_old(conn):
    # Skip the feasibility pre-check: the partial unique index alone must refuse, and the
    # cancellation of SHP1006's old appointment in the same transaction must be undone.
    c = cons_for(conn, "SHP1006")
    res = engine.book_slot(conn, shipment_id="SHP1006", slot_id="SLOT-JAI-005", cons=c, skip_feasibility=True)
    assert res["status"] == "SLOT_TAKEN"
    old = appt(conn, "APT1006")
    assert (old["appointment_status"], old["is_current"], old["cancellation_reason"]) == ("CONFIRMED", 1, None)
    assert row(conn, "SELECT COUNT(*) AS n FROM appointments WHERE slot_id='SLOT-JAI-005'")["n"] == 1
    assert not conn.in_transaction and engine.integrity_report(conn)["ok"]


def test_idempotent_replay(booted):
    c = cons_for(booted, "SHP1012")
    a = engine.book_slot(booted, shipment_id="SHP1012", slot_id="SLOT-JAI-047", cons=c, idem_key="THR002:MSG9:book")
    b = engine.book_slot(booted, shipment_id="SHP1012", slot_id="SLOT-JAI-047", cons=c, idem_key="THR002:MSG9:book")
    assert a["status"] == "BOOKED" and b["status"] == "BOOKED" and b["replayed"] is True
    assert a["appointment_id"] == b["appointment_id"]
    assert row(booted, "SELECT COUNT(*) AS n FROM appointments WHERE shipment_id='SHP1012' "
                       "AND appointment_status='CONFIRMED'")["n"] == 1


def test_forbidden_cross_driver(conn):
    res = engine.book_slot(conn, shipment_id="SHP1020", slot_id="SLOT-JAI-026", cons=cons_for(conn, "SHP1020"),
                           actor_driver_id="DRV001")
    assert res["status"] == "FORBIDDEN"
    assert appt(conn, "APT1020")["appointment_status"] == "CONFIRMED"
    assert engine.book_slot(conn, shipment_id="SHP9999", slot_id="SLOT-JAI-026", cons=cons_for(conn, "SHP1020"),
                            actor_driver_id="DRV001")["status"] == "FORBIDDEN"
    assert engine.cancel_appointment(conn, "APT1020", "DRIVER_CANCELLED", actor_driver_id="DRV001")["status"] \
        == "FORBIDDEN"


def test_busy_is_reported_not_lost(db_path):
    from setuhaul import db
    holder = db.connect(db_path)
    other = db.connect(db_path)
    other.execute("PRAGMA busy_timeout = 50")
    holder.execute("BEGIN IMMEDIATE")
    try:
        res = engine.book_slot(other, shipment_id="SHP1012", slot_id="SLOT-JAI-047",
                               cons=cons_for(other, "SHP1012"), idem_key="busy-1")
    finally:
        holder.execute("ROLLBACK")
    assert res["status"] == "BUSY"
    assert row(other, "SELECT COUNT(*) AS n FROM idempotency_keys WHERE key='book:busy-1'")["n"] == 0
    holder.close()
    other.close()


def test_cancel_appointment(conn):
    res = engine.cancel_appointment(conn, "APT1020", "DRIVER_CANCELLED", actor_driver_id="DRV004")
    assert res["status"] == "CANCELLED"
    assert appt(conn, "APT1020")["is_current"] == 0
    assert engine.cancel_appointment(conn, "APT1020", "X")["status"] == "NOT_ACTIVE"
    assert engine.cancel_appointment(conn, "NOPE", "X")["status"] == "NOT_FOUND"


# ------------------------------------------------------------------ pending confirmations

def test_pending_expiry_timing(conn):
    assert engine.expire_pending(conn, now=T("2026-08-04T10:00:00+05:30")) == []
    first = engine.expire_pending(conn, now=T("2026-08-04T10:05:00+05:30"))
    assert [e["appointment_id"] for e in first] == ["APT1013A"]  # 09:32 + 30 min
    second = engine.expire_pending(conn, now=T("2026-08-04T10:42:00+05:30"))
    assert [e["appointment_id"] for e in second] == ["APT1014A"]
    a = appt(conn, "APT1014A")
    assert (a["appointment_status"], a["is_current"], a["cancellation_reason"]) == \
        ("CANCELLED", 0, "CONFIRMATION_EXPIRED")
    msg = row(conn, "SELECT * FROM operational_messages WHERE shipment_id='SHP1014' AND channel='WHATSAPP'")
    assert msg and msg["delivery_status"] == "QUEUED" and "lapsed" in msg["message_body"]


def test_failed_email_is_never_a_confirmation(conn):
    # OM004 shows a FAILED warehouse email. A pending request whose only message failed stays
    # pending until its deadline and then expires; it is never treated as confirmed.
    assert row(conn, "SELECT delivery_status FROM operational_messages WHERE operational_message_id='OM004'")[
        "delivery_status"] == "FAILED"
    conn.execute("UPDATE operational_messages SET delivery_status='FAILED' WHERE operational_message_id='OM002'")
    engine.expire_pending(conn, now=T("2026-08-04T10:01:00+05:30"))
    assert appt(conn, "APT1013A")["appointment_status"] == "PENDING_CONFIRMATION"
    engine.expire_pending(conn, now=T("2026-08-04T10:03:00+05:30"))
    assert appt(conn, "APT1013A")["appointment_status"] == "CANCELLED"
    assert row(conn, "SELECT COUNT(*) AS n FROM appointments WHERE appointment_id='APT1013A' "
                     "AND confirmed_at IS NOT NULL")["n"] == 0


def test_after_hours_request_keeps_old_and_approval_flips_current(booted):
    c = cons_for(booted, "SHP1006")
    res = engine.book_slot(booted, shipment_id="SHP1006", slot_id="SLOT-JAI-056", cons=c)  # D4 21:00
    assert res["status"] == "PENDING_APPROVAL" and "keep D4 at 10:00" in res["summary"]
    new = appt(booted, res["appointment_id"])
    assert (new["appointment_status"], new["is_current"]) == ("PENDING_CONFIRMATION", 0)
    assert appt(booted, "APT1006")["is_current"] == 1
    card = next(c for c in engine.list_cards(booted, "FAC-JAI-01")
                if c["kind"] == "APPROVAL_REQUIRED" and c["status"] == "OPEN")
    assert card["appointment_id"] == res["appointment_id"] and isinstance(card["payload"]["facts"], str)
    out = engine.decide_card(booted, card["card_id"], action="approve", coordinator_id="COORD-JAI-1",
                             facility_id="FAC-JAI-01")
    assert out["status"] == "COMMITTED" and out["card"]["status"] == "RESOLVED"
    new = appt(booted, res["appointment_id"])
    assert (new["appointment_status"], new["is_current"]) == ("CONFIRMED", 1)
    assert appt(booted, "APT1006")["appointment_status"] == "CANCELLED"
    assert engine.integrity_report(booted)["ok"]


def test_reject_keeps_old(booted):
    res = engine.book_slot(booted, shipment_id="SHP1006", slot_id="SLOT-JAI-056", cons=cons_for(booted, "SHP1006"))
    out = engine.reject_pending(booted, res["appointment_id"], coordinator_id="COORD-JAI-1")
    assert out["status"] == "COMMITTED" and out["kept_appointment_id"] == "APT1006"
    assert appt(booted, res["appointment_id"])["appointment_status"] == "REJECTED"
    assert appt(booted, "APT1006")["is_current"] == 1


def test_pending_request_expires_and_old_stays(booted):
    res = engine.book_slot(booted, shipment_id="SHP1006", slot_id="SLOT-JAI-056", cons=cons_for(booted, "SHP1006"))
    out = engine.expire_pending(booted, now=T("2026-08-04T11:13:00+05:30"))
    assert [e["appointment_id"] for e in out] == [res["appointment_id"]]
    assert out[0]["kept_appointment_id"] == "APT1006"
    card = row(booted, "SELECT status FROM coordinator_cards WHERE appointment_id=?", (res["appointment_id"],))
    assert card["status"] == "RESOLVED"


# ------------------------------------------------------------------ escalation (SHP1015)

def test_shp1015_no_options_escalation_handoff_complete(booted):
    s = shp(booted, "SHP1015")
    assert engine.search_options(booted, "SHP1015", engine.default_constraints(booted, s))["options"] == []
    card = next(c for c in engine.list_cards(booted, "FAC-JAI-01") if c["kind"] == "NO_FEASIBLE_SLOT")
    assert card["shipment_id"] == "SHP1015" and card["status"] == "OPEN"
    esc = row(booted, "SELECT * FROM escalations WHERE escalation_id=?", (card["escalation_id"],))
    import json
    h = json.loads(esc["handoff_json"])
    for key in ("shipment", "driver", "contact_phone", "current_appointment", "revised_eta", "constraints",
                "slots_checked", "summary", "transcript", "suggested_action"):
        assert h[key], key
    assert h["revised_eta"]["eta_hhmm"] == "18:30" and h["revised_eta"]["source"] == "DRIVER_DECLARED"
    jaipur_slots = row(booted, "SELECT COUNT(*) AS n FROM appointment_slots WHERE facility_id='FAC-JAI-01'")["n"]
    assert len(h["slots_checked"]) == jaipur_slots - 1  # all but its own current slot
    d5_evening = [r for r in h["slots_checked"] if r["dock_code"] == "D5" and r["start_hhmm"] >= "18:00"]
    assert d5_evening and all(any(x["code"] == "DOCK_EVENT" for x in r["reasons"]) for r in d5_evening)
    assert h["transcript"]["thread_id"] == "THR005" and len(h["transcript"]["messages"]) == 2
    assert "after-hours reefer start" in h["suggested_action"] and "RULE" not in h["suggested_action"]
    assert esc["escalation_id"].startswith("ESC-")


def test_reply_on_escalation_card_goes_to_thread(booted):
    card = next(c for c in engine.list_cards(booted, "FAC-JAI-01") if c["kind"] == "NO_FEASIBLE_SLOT")
    out = engine.decide_card(booted, card["card_id"], action="reply", coordinator_id="COORD-JAI-1",
                             facility_id="FAC-JAI-01", text="Calling you in 5 minutes.")
    assert out["status"] == "COMMITTED" and out["card"]["status"] == "OPEN"
    (m,) = [m for m in chat_store(booted).messages("THR005") if m.sender == "OPERATIONS"]
    assert m.text == "Calling you in 5 minutes."
    out = engine.decide_card(booted, card["card_id"], action="resolve", coordinator_id="COORD-JAI-1",
                             facility_id="FAC-JAI-01")
    assert out["card"]["status"] == "RESOLVED"
    assert row(booted, "SELECT status FROM escalations WHERE escalation_id=?", (card["escalation_id"],))[
        "status"] == "RESOLVED"


def test_decide_card_scoping(booted):
    card = engine.list_cards(booted, "FAC-JAI-01")[0]
    assert engine.decide_card(booted, card["card_id"], action="resolve", coordinator_id="COORD-GGN-1",
                              facility_id="FAC-GGN-01")["status"] == "FORBIDDEN"
    assert engine.decide_card(booted, "CARD-NOPE", action="resolve", coordinator_id="COORD-JAI-1",
                              facility_id="FAC-JAI-01")["status"] == "NOT_FOUND"


# ------------------------------------------------------------------ CRITICAL loads: candidates on the no-slot card

EARLY = Constraints(eta=T("2026-08-04T10:50:00+05:30"), source="DRIVER_DECLARED")
# Ready 10:50 (75 min unload) but must finish by 12:20: every free slot is excluded, so there is no feasible slot.
NO_SLOT = Constraints(eta=T("2026-08-04T10:50:00+05:30"), source="DRIVER_DECLARED",
                      latest_finish=T("2026-08-04T12:20:00+05:30"))
APPT_SQL = "SELECT appointment_id, appointment_status FROM appointments ORDER BY appointment_id"


def open_crit_card(conn: sqlite3.Connection, cons: Constraints, *, kind: str = "DRIVER_REQUEST",
                   sid: str = "SHP1014") -> dict:
    """Escalate a load the way the chat does; a CRITICAL load's card carries the candidate list."""
    return engine.escalate(conn, reason_code="NO_FEASIBLE_SLOT" if kind == "NO_FEASIBLE_SLOT" else "DRIVER_REQUEST",
                           shipment_id=sid, driver_id=shp(conn, sid)["driver_id"], thread_id="THR004", cons=cons,
                           search=None, summary="Test escalation.", transcript=None, suggested_action=None,
                           card_kind=kind)


def critical_card(conn: sqlite3.Connection, sid: str = "SHP1014") -> dict:
    return next(c for c in engine.list_cards(conn, "FAC-JAI-01")
                if "candidates" in c["payload"] and c["shipment_id"] == sid and c["status"] == "OPEN")


def setup_swap(conn: sqlite3.Connection, *, cons: Constraints = EARLY,
               kind: str = "DRIVER_REQUEST") -> tuple[dict, dict]:
    """SHP1012 (now due 10:55) takes D2 11:00, then SHP1014 (CRITICAL, ready 10:50) asks for a person."""
    conn.execute("INSERT INTO eta_updates(eta_update_id, shipment_id, source_type, reported_by_driver_id, "
                 "declared_eta_ts, confidence_code, created_at) VALUES ('ETA-T2','SHP1012','DRIVER_DECLARED','DRV012',"
                 "'2026-08-04T10:55:00+05:30','HIGH','2026-08-04T10:40:00+05:30')")
    assert engine.book_slot(conn, shipment_id="SHP1012", slot_id="SLOT-JAI-018",
                            cons=cons_for(conn, "SHP1012"))["status"] == "BOOKED"
    res = open_crit_card(conn, cons, kind=kind)
    cand = next(x for x in res["card"]["payload"]["candidates"] if x["slot_id"] == "SLOT-JAI-018")
    return res, cand


def decide_move(conn: sqlite3.Connection, card_id: str, cand: dict, slot_id: str = "SLOT-JAI-018") -> dict:
    return engine.decide_card(conn, card_id, action="approve_move", coordinator_id="COORD-JAI-1",
                              facility_id="FAC-JAI-01", candidate_slot_id=slot_id, fingerprint=cand["fingerprint"])


def test_seeded_critical_loads_open_no_card(booted):
    """SHP1014 and SHP1009 are CRITICAL but each has a feasible slot: no coordinator card, nothing booked."""
    cards = engine.list_cards(booted, "FAC-JAI-01")
    assert not [c for c in cards if c["shipment_id"] in ("SHP1014", "SHP1009")]
    assert not [c for c in cards if "candidates" in c["payload"]]
    assert engine.search_options(booted, "SHP1014", cons_for(booted, "SHP1014"))["options"]
    assert engine.refresh_critical_cards(booted, "FAC-JAI-01") == []
    assert shp(booted, "SHP1014")["appointment"] is None


def test_critical_with_a_feasible_free_slot_opens_no_card(booted):
    """EARLY has a free slot (D2 12:00): the load is treated like any other driver."""
    before = rows(booted, APPT_SQL)
    assert engine.search_options(booted, "SHP1014", EARLY)["options"]
    assert not [c for c in engine.list_cards(booted, "FAC-JAI-01") if c["shipment_id"] == "SHP1014"]
    assert rows(booted, APPT_SQL) == before


def test_critical_without_a_feasible_slot_opens_one_no_slot_card_with_candidates(booted):
    """A latest finish that excludes every free slot: one NO_FEASIBLE_SLOT card, with candidates, nothing booked."""
    res, cand = setup_swap(booted, cons=NO_SLOT, kind="NO_FEASIBLE_SLOT")      # SHP1012 now holds D2 11:00
    assert engine.search_options(booted, "SHP1014", NO_SLOT)["options"] == []
    card = res["card"]
    p = card["payload"]
    assert card["kind"] == "NO_FEASIBLE_SLOT" and card["priority_code"] == "CRITICAL"
    assert [c["card_id"] for c in engine.list_cards(booted, "FAC-JAI-01")
            if c["shipment_id"] == "SHP1014" and c["status"] == "OPEN"] == [card["card_id"]]
    assert p["reference"] is None and p["fallback"] is None and p["fallback_slot_id"] is None
    assert [a["id"] for a in p["actions"]] == ["resolve", "approve_move", "reply"]
    assert p["constraints"]["latest_finish"].startswith("2026-08-04T12:20")
    assert cand["holder"]["shipment_id"] == "SHP1012" and cand["approvable"]
    assert cand["holder_alternative"] and cand["minutes_gained"] is None
    assert shp(booted, "SHP1014")["appointment"] is None                  # nothing books without approval
    assert row(booted, "SELECT status FROM escalations WHERE escalation_id=?", (card["escalation_id"],))


def test_card_for_a_non_critical_load_has_no_candidates(booted):
    res = open_crit_card(booted, cons_for(booted, "SHP1012"), kind="NO_FEASIBLE_SLOT", sid="SHP1012")
    assert "candidates" not in res["card"]["payload"] and "approve_move" not in {
        a["id"] for a in res["card"]["payload"]["actions"]}
    out = engine.decide_card(booted, res["card"]["card_id"], action="approve_move", coordinator_id="COORD-JAI-1",
                             facility_id="FAC-JAI-01", candidate_slot_id="SLOT-JAI-018", fingerprint="x")
    assert out["status"] == "REFUSED"


def test_coordinator_approves_the_free_reference(booted):
    res, _ = setup_swap(booted)
    ref = next(c for c in res["card"]["payload"]["candidates"] if c["slot_id"] == "SLOT-JAI-019")
    out = decide_move(booted, res["card"]["card_id"], ref, "SLOT-JAI-019")
    assert out["status"] == "COMMITTED", out
    a = shp(booted, "SHP1014")["appointment"]
    assert a["slot_id"] == "SLOT-JAI-019" and a["booking_source"] == "MANUAL_OVERRIDE"
    assert engine.integrity_report(booted)["ok"]


def test_critical_candidates_flags(booted):
    before = {r["appointment_id"] for r in rows(booted, "SELECT appointment_id FROM appointments")}
    res, cand = setup_swap(booted)
    added = rows(booted, "SELECT shipment_id FROM appointments WHERE appointment_id NOT IN (%s)"
                 % ",".join("?" * len(before)), tuple(before))
    assert [a["shipment_id"] for a in added] == ["SHP1012"]       # only the test's own booking for SHP1012
    assert shp(booted, "SHP1014")["appointment"] is None          # opening the card booked nothing
    p = res["card"]["payload"]
    assert p["reference"]["kind"] == "FREE_OPTION" and p["reference"]["slot_id"] == "SLOT-JAI-019"
    assert res["card"]["card_id"] == critical_card(booted)["card_id"]
    by_slot = {c["slot_id"]: c for c in p["candidates"]}
    assert set(by_slot) == {"SLOT-JAI-018", "SLOT-JAI-046", "SLOT-JAI-019"}
    assert by_slot["SLOT-JAI-019"]["free"] and by_slot["SLOT-JAI-019"]["minutes_gained"] == 0
    assert cand["holder"]["shipment_id"] == "SHP1012" and cand["holder"]["status"] == "confirmed"
    assert cand["approvable"] and cand["minutes_gained"] == 60 and cand["holder_alternative"]
    d4 = by_slot["SLOT-JAI-046"]
    flag_codes = {f["code"] for f in d4["flags"]}
    assert {"HOLDER_PRIORITY", "STARTS_SOON", "HOLDER_CRITICAL"} <= flag_codes
    assert all("text" in f and "warn" in f for f in d4["flags"])
    assert engine.critical_candidates(booted, "SHP1014", EARLY)


def test_another_critical_holder_is_shown_but_not_approvable(booted):
    res, _ = setup_swap(booted)
    d4 = next(c for c in res["card"]["payload"]["candidates"] if c["slot_id"] == "SLOT-JAI-046")
    assert d4["holder"]["priority"] == "CRITICAL" and d4["minutes_gained"] >= 30
    assert not d4["approvable"] and d4["not_approvable_reason"] == "Held by another critical load" or \
        "critical" in d4["not_approvable_reason"].lower()
    before = rows(booted, APPT_SQL)
    out = decide_move(booted, res["card"]["card_id"], d4, "SLOT-JAI-046")
    assert out["status"] == "REFUSED" and "critical" in out["reason"].lower()
    assert rows(booted, APPT_SQL) == before


def test_swap_approve_atomic(booted):
    res, cand = setup_swap(booted, cons=NO_SLOT, kind="NO_FEASIBLE_SLOT")
    assert shp(booted, "SHP1014")["appointment"] is None
    holder_old = cand["holder"]["appointment_id"]
    out = decide_move(booted, res["card"]["card_id"], cand)
    assert out["status"] == "COMMITTED", out
    crit = shp(booted, "SHP1014")["appointment"]
    assert crit["slot_id"] == "SLOT-JAI-018" and crit["booking_source"] == "MANUAL_OVERRIDE"
    assert appt(booted, holder_old)["cancellation_reason"] == "MOVED_BY_COORDINATOR"
    holder_now = shp(booted, "SHP1012")["appointment"]
    assert holder_now["slot_id"] == cand["holder_alternative"]["slot_id"]
    assert out["card"]["status"] == "RESOLVED"
    assert row(booted, "SELECT status FROM escalations WHERE escalation_id=?", (res["card"]["escalation_id"],))[
        "status"] == "RESOLVED"
    assert engine.integrity_report(booted)["ok"]
    assert events(booted, "swap.committed") and events(booted, "appointment.moved")


def test_swap_releases_own_booking(booted):
    """When the critical truck already holds a slot, a committed move releases it in the same transaction."""
    setup_swap(booted)
    assert engine.book_slot(booted, shipment_id="SHP1014", slot_id="SLOT-JAI-019", cons=EARLY)["status"] == "BOOKED"
    own = shp(booted, "SHP1014")["appointment"]["appointment_id"]
    res = open_crit_card(booted, EARLY)
    p = res["card"]["payload"]
    assert p["reference"]["kind"] == "CURRENT_BOOKING" and p["fallback"]["slot_id"] == "SLOT-JAI-019"
    assert "SLOT-JAI-019" not in {x["slot_id"] for x in p["candidates"]}
    cand = next(x for x in p["candidates"] if x["slot_id"] == "SLOT-JAI-018")
    out = decide_move(booted, res["card"]["card_id"], cand)
    assert out["status"] == "COMMITTED", out
    assert appt(booted, own)["cancellation_reason"] == "SWAP_BY_COORDINATOR"
    assert shp(booted, "SHP1014")["appointment"]["slot_id"] == "SLOT-JAI-018"
    assert engine.integrity_report(booted)["ok"]


def test_swap_stale_fingerprint_refused(booted):
    res, cand = setup_swap(booted)
    booted.execute("INSERT INTO facility_checkins(checkin_id, shipment_id, facility_id, gate_in_ts, queue_state, "
                   "updated_at) VALUES ('CHK-T1','SHP1012','FAC-JAI-01','2026-08-04T10:46:00+05:30',"
                   "'WAITING_EARLY','2026-08-04T10:46:00+05:30')")
    before = rows(booted, APPT_SQL)
    out = decide_move(booted, res["card"]["card_id"], cand)
    assert out["status"] == "REFUSED_STALE"
    assert "SHP1012 checked in at the gate 10:46" in out["reason"] and out["reason"].startswith("Not committed")
    assert rows(booted, APPT_SQL) == before
    assert out["card"]["kind"] == "DRIVER_REQUEST" and out["card"]["payload"]["facts"]   # the card keeps its own facts
    fresh = next(c for c in out["card"]["payload"]["candidates"] if c["slot_id"] == "SLOT-JAI-018")
    assert fresh["fingerprint"] != cand["fingerprint"] and "AT_GATE" in {f["code"] for f in fresh["flags"]}
    again = decide_move(booted, res["card"]["card_id"], fresh)
    assert again["status"] == "COMMITTED"


def test_swap_unloading_holder_refused(booted):
    setup_swap(booted)
    booted.execute("INSERT INTO facility_checkins(checkin_id, shipment_id, facility_id, gate_in_ts, dock_in_ts, "
                   "queue_state, updated_at) VALUES ('CHK-T2','SHP1012','FAC-JAI-01','2026-08-04T10:40:00+05:30',"
                   "'2026-08-04T10:41:00+05:30','IN_DOCK','2026-08-04T10:41:00+05:30')")
    res = open_crit_card(booted, EARLY)
    cand = next(x for x in res["card"]["payload"]["candidates"] if x["slot_id"] == "SLOT-JAI-018")
    assert not cand["approvable"] and "unloading" in cand["not_approvable_reason"]
    before = rows(booted, APPT_SQL)
    out = decide_move(booted, res["card"]["card_id"], cand)
    assert out["status"] == "REFUSED" and "unloading" in out["reason"]
    assert rows(booted, APPT_SQL) == before


def test_resolve_on_a_critical_card_books_nothing(booted):
    card = setup_swap(booted)[0]["card"]
    before = rows(booted, APPT_SQL)
    out = engine.decide_card(booted, card["card_id"], action="resolve", coordinator_id="COORD-JAI-1",
                             facility_id="FAC-JAI-01")
    assert out["status"] == "COMMITTED" and out["card"]["status"] == "RESOLVED"
    assert rows(booted, APPT_SQL) == before


def test_critical_card_redraws_when_the_picture_changes(booted):
    """The ticker redraws an open critical card whose candidates changed, once, and stays quiet otherwise."""
    res, _ = setup_swap(booted)
    card_id = res["card"]["card_id"]
    assert engine.refresh_critical_cards(booted, "FAC-JAI-01") == []
    booted.execute("INSERT INTO facility_checkins(checkin_id, shipment_id, facility_id, gate_in_ts, dock_in_ts, "
                   "queue_state, updated_at) VALUES ('CHK-T4','SHP1012','FAC-JAI-01','2026-08-04T10:40:00+05:30',"
                   "'2026-08-04T10:41:00+05:30','IN_DOCK','2026-08-04T10:41:00+05:30')")
    assert engine.refresh_critical_cards(booted, "FAC-JAI-01") == [card_id]
    cand = next(x for x in critical_card(booted)["payload"]["candidates"] if x["slot_id"] == "SLOT-JAI-018")
    assert not cand["approvable"]
    assert engine.refresh_critical_cards(booted, "FAC-JAI-01") == []


# ------------------------------------------------------------------ invalidated bookings

def test_detect_invalidated_once_and_rebook(conn):
    cards = engine.detect_invalidated(conn, "FAC-JAI-01")
    assert [c["shipment_id"] for c in cards] == ["SHP1005"]
    assert engine.detect_invalidated(conn, "FAC-JAI-01") == []
    engine.expire_pending(conn)
    out = engine.decide_card(conn, cards[0]["card_id"], action="rebook", coordinator_id="COORD-JAI-1",
                             facility_id="FAC-JAI-01")
    assert out["status"] == "COMMITTED"
    new = appt(conn, out["appointment_id"])
    assert new["booking_source"] == "MANUAL_OVERRIDE" and new["replaced_appointment_id"] == "APT1005"
    assert appt(conn, "APT1005")["cancellation_reason"] == "MOVED_BY_COORDINATOR"
    s = shp(conn, "SHP1005")
    assert int(row(conn, "SELECT max_vehicle_weight_kg AS m FROM docks WHERE dock_id=?",
                   (s["appointment"]["dock_id"],))["m"]) >= 20500


# ------------------------------------------------------------------ notifications, board, log, bootstrap

def test_notify_driver_prefers_conversation(conn):
    st = chat_store(conn)
    st.create(ConvState("THR-CONV2", "DRV012", "OFFERED", "SHP1012", {}, opened_at="2026-08-04T10:40:00+05:30",
                        updated_at="2026-08-04T10:40:00+05:30"))
    st.save(st.load("THR-CONV2"))                                   # the shipment index points at saved conversations
    out = engine.notify_driver(conn, "SHP1012", "Test message")
    assert out and out["channel"] == "CHAT" and out["message_id"].startswith("MSG-")
    (m,) = st.messages("THR-CONV2")
    assert m.id == out["message_id"] and m.sender == "AGENT" and m.text == "Test message"
    assert engine.notify_driver(conn, "SHP1006", "x")["channel"] == "WHATSAPP"


def test_board_shape(booted):
    b = engine.board(booted, "FAC-JAI-01")
    assert b["day"] == "Tue 4 Aug" and b["now_hhmm"] == "10:42"
    assert b["facility"]["open"] == "06:00" and len(b["docks"]) == 6
    slots = {s["slot_id"]: s for s in b["slots"]}
    assert slots["SLOT-JAI-015"]["holder"]["status"] == "in_progress"
    assert slots["SLOT-JAI-001"]["holder"]["status"] == "completed"
    assert slots["SLOT-JAI-017"]["holder"]["status"] == "cancelled"
    assert slots["SLOT-JAI-019"]["holder"]["status"] == "no_show"     # SHP1018's no-show; nothing booked at bootstrap
    assert engine.book_slot(booted, shipment_id="SHP1014", slot_id="SLOT-JAI-019",
                            cons=cons_for(booted, "SHP1014"))["status"] == "BOOKED"
    b = engine.board(booted, "FAC-JAI-01")
    slots = {s["slot_id"]: s for s in b["slots"]}
    assert slots["SLOT-JAI-019"]["holder"]["shipment_id"] == "SHP1014"  # active wins over NO_SHOW
    assert slots["SLOT-JAI-031"]["holder"] is None and slots["SLOT-JAI-031"]["slot_status"] == "BLOCKED"
    allowed = {"completed", "in_progress", "confirmed", "pending", "cancelled", "no_show"}
    assert {s["holder"]["status"] for s in b["slots"] if s["holder"]} <= allowed
    held = next(s["holder"] for s in b["slots"] if s["holder"] and s["holder"]["shipment_id"] == "SHP1014")
    assert held["priority"] in {"LOW", "NORMAL", "HIGH", "CRITICAL"} and held["dock_type"] in {"standard", "reefer", "heavy", "any"}
    assert isinstance(held["load_kg"], int) and held["load_kg"] > 0 and held["product"]
    assert {e["dock_code"] for e in b["dock_events"]} == {"D2", "D3", "D5"}
    wl = {w["shipment_id"]: w for w in b["waitlist"]}
    assert "SHP1013" in wl and wl["SHP1012"]["load"] == "Standard · 8,000 kg"


def test_log_newest_first_and_event_kinds(booted):
    lines = engine.log(booted, "FAC-JAI-01")
    assert lines and lines[0]["event_id"] > lines[-1]["event_id"] and all(l["text"] for l in lines)
    allowed = {"appointment.booked", "appointment.pending", "appointment.approved", "appointment.rejected",
               "appointment.cancelled", "appointment.expired", "appointment.moved", "appointment.invalidated",
               "card.opened", "card.resolved", "card.updated", "swap.committed", "eta.updated", "chat.message"}
    assert {r["kind"] for r in rows(booted, "SELECT DISTINCT kind FROM event_log")} <= allowed


def test_bootstrap_idempotent(conn):
    first = engine.bootstrap(conn)
    assert first["expired"] == ["APT1013A", "APT1014A"]
    assert "critical" not in first
    assert [e["shipment_id"] for e in first["escalated"]] == ["SHP1015"]
    counts = lambda: (row(conn, "SELECT COUNT(*) AS n FROM coordinator_cards")["n"],  # noqa: E731
                      row(conn, "SELECT COUNT(*) AS n FROM event_log")["n"],
                      row(conn, "SELECT COUNT(*) AS n FROM appointments")["n"])
    before = counts()
    assert engine.bootstrap(conn)["already"] is True
    assert counts() == before
    kinds = [c["kind"] for c in engine.list_cards(conn, "FAC-JAI-01")]
    assert set(kinds) == {"BOOKING_INVALIDATED", "NO_FEASIBLE_SLOT"}   # no swap card for the seeded critical loads
    slips = sorted(c["slip_no"] for c in engine.list_cards(conn, "FAC-JAI-01"))
    assert slips == ["SH-0241", "SH-0242"]


def test_integrity_report_detects_violation(conn):
    conn.execute("DROP INDEX ux_active_appointment_per_slot")
    conn.execute("INSERT INTO appointments(appointment_id, shipment_id, slot_id, appointment_status, booking_source, "
                 "is_current, booked_at, updated_at) VALUES ('APT-X','SHP1012','SLOT-JAI-005','CONFIRMED','PLANNER',1,"
                 "'2026-08-04T10:00:00+05:30','2026-08-04T10:00:00+05:30')")
    rep = engine.integrity_report(conn)
    assert rep["double_bookings"] == 1 and not rep["ok"]


@pytest.mark.parametrize("sid", ["SHP1006", "SHP1012", "SHP1013", "SHP1016"])
def test_every_option_passes_a_fresh_check(booted, sid):
    c = cons_for(booted, sid)
    for o in engine.search_options(booted, sid, c, limit=0)["options"]:
        assert engine.check_slot(booted, shp(booted, sid), o["slot_id"], c).ok



def test_no_alternative_flag_says_why_the_holder_cannot_move():
    """The block on a held candidate names the holder's ready time, finish-by and what rules out each slot."""
    from setuhaul.engine import Constraints, _no_alternative_text
    cons = Constraints(eta=clock.parse("2026-08-04T11:10:00+05:30"),
                       latest_finish=clock.parse("2026-08-04T13:30:00+05:30"))
    search = {"rejected": [
        {"reasons": [{"code": "SLOT_STARTED"}]},                          # in the past: not counted
        {"reasons": [{"code": "WEIGHT_OVER_DOCK_LIMIT"}]},                # never usable: not counted
        {"reasons": [{"code": "OCCUPIED"}]},
        {"reasons": [{"code": "DOCK_EVENT"}]},
        {"reasons": [{"code": "AFTER_LATEST_FINISH"}, {"code": "OCCUPIED"}]},
    ]}
    assert _no_alternative_text("SHP1012", cons, search) == (
        "SHP1012 has no other slot that fits today: ready 11:10, must finish by 13:30; of the 3 compatible slots "
        "after that, 1 taken, 1 on a blocked dock, 1 end after 13:30.")
    assert _no_alternative_text("SHP1012", Constraints(eta=cons.eta), {"rejected": []}) == (
        "SHP1012 has no other slot that fits today: ready 11:10; no compatible dock has a slot after that.")
