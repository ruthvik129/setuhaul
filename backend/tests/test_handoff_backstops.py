"""Hand-off backstops and the case header on coordinator cards.

The brief puts penalties / compensation / customer commitments and contradictory data with a person ("A person
approves or takes over"). The agent is told to escalate them; these tests script an agent that does NOT, and
check that code escalates anyway (like SAFETY, cancel and regulated cargo). The case header tests check that every
card, whatever its kind, carries the load's priority, the driver, what the driver said and what was checked.
"""

from __future__ import annotations

import json

from agent_fakes import Chat, escalate, finish, search, status

from setuhaul import engine
from setuhaul.db import row, rows


def _open_card(conn, thread_id: str) -> dict:
    esc = row(conn, "SELECT * FROM escalations WHERE thread_id=? ORDER BY created_at DESC LIMIT 1", (thread_id,))
    assert esc, "no escalation was opened"
    card = row(conn, "SELECT * FROM coordinator_cards WHERE escalation_id=?", (esc["escalation_id"],))
    return {"esc": esc, "card": card, "handoff": json.loads(esc["handoff_json"])}


def _appointments(conn, sid: str) -> list[dict]:
    return rows(conn, "SELECT appointment_id, appointment_status, is_current FROM appointments WHERE shipment_id=? "
                      "ORDER BY appointment_id", (sid,))


def _nets(conn, thread_id: str) -> list[str]:
    return [json.loads(r["detail_json"]).get("rule", "") for r in
            rows(conn, "SELECT detail_json FROM agent_traces WHERE thread_id=? AND step='safety_net'", (thread_id,))]


# ------------------------------------------------------------------------------------------- penalty backstop

def test_penalty_question_escalates_even_when_the_agent_misses_it(booted):
    """read_message flag false, finish_turn does nothing: the phrase alone sends it to a person, nothing is booked."""
    before = _appointments(booted, "SHP1013")
    c = Chat(booted, "DRV013")
    c.say("Will I be charged detention if I miss my slot?", x=dict(intent="OTHER"), ex=[finish("NO_ACTION")])
    assert c.r["stage"] == "WITH_COORDINATOR"
    assert "charges or compensation" in c.last() and "coordinator" in c.last()
    got = _open_card(booted, c.r["thread_id"])
    assert got["esc"]["reason_code"] == "PENALTY_OR_COMPENSATION"
    assert got["card"]["kind"] == "DRIVER_REQUEST" and got["card"]["priority_code"] == "HIGH"
    assert "penalty or compensation" in got["card"]["title"]
    assert got["handoff"]["transcript"]["messages"][-1]["text"].startswith("Will I be charged")
    assert any("PENALTY_OR_COMPENSATION" in n for n in _nets(booted, c.r["thread_id"]))
    assert _appointments(booted, "SHP1013") == before


def test_customer_commitment_escalates_from_the_read_message_flag(booted):
    """No keyword in the text: the flag the agent set in read_message is enough."""
    c = Chat(booted, "DRV013")
    c.say("customer ko 12 baje ka promise kiya tha", x=dict(intent="OTHER", penalty_or_commitment_mentioned=True,
                                                            language="mixed"),
          ex=[finish("NO_ACTION")])
    assert c.r["stage"] == "WITH_COORDINATOR"
    assert _open_card(booted, c.r["thread_id"])["esc"]["reason_code"] == "PENALTY_OR_COMPENSATION"


def test_penalty_backstop_overrides_an_offer(booted):
    """The agent searched and wants to offer options; the penalty question still goes to a person first."""
    c = Chat(booted, "DRV013")
    c.say("Reaching 12:40, no time limit. Will there be a penalty?",
          x=dict(intent="REPORT_DELAY", arrival_time="12:40", no_finish_constraint=True),
          ex=[search("SHP1013", "12:40", "HIGH", "none"), finish("OFFER_OPTIONS")])
    assert c.r["stage"] == "WITH_COORDINATOR"
    assert _open_card(booted, c.r["thread_id"])["esc"]["reason_code"] == "PENALTY_OR_COMPENSATION"


def test_agent_escalating_itself_is_not_doubled(booted):
    c = Chat(booted, "DRV013")
    c.say("Will I be charged detention?", x=dict(intent="OTHER", penalty_or_commitment_mentioned=True),
          ex=[escalate("PENALTY_OR_COMPENSATION", "Driver asks about detention charges."), finish("ESCALATED")])
    assert c.r["stage"] == "WITH_COORDINATOR"
    assert row(booted, "SELECT COUNT(*) AS n FROM escalations WHERE thread_id=?", (c.r["thread_id"],))["n"] == 1


def test_fine_meaning_okay_is_not_a_penalty(booted):
    c = Chat(booted, "DRV013")
    c.say("I'm fine, all good", x=dict(intent="OTHER"), ex=[finish("NO_ACTION")])
    assert c.r["stage"] != "WITH_COORDINATOR"
    assert row(booted, "SELECT COUNT(*) AS n FROM escalations WHERE thread_id=?", (c.r["thread_id"],))["n"] == 0


# ------------------------------------------------------------------------------ contradictory data backstop

def test_at_the_gate_without_check_in_escalates(booted):
    """SHP1013 is in transit with no gate check-in. The driver says they are at the gate; the agent misses the
    claim and just answers status. Code compares the claim with facility_checkins and hands off."""
    c = Chat(booted, "DRV013")
    c.say("I'm at the gate, where do I go?", x=dict(intent="CHECK_STATUS"),
          ex=[status("SHP1013"), finish("ANSWER_STATUS")])
    assert c.r["stage"] == "WITH_COORDINATOR"
    assert "records don't match" in c.last()
    got = _open_card(booted, c.r["thread_id"])
    assert got["esc"]["reason_code"] == "CONTRADICTORY_DATA"
    assert "no gate check-in" in got["handoff"]["summary"]
    assert any("CONTRADICTORY_DATA" in n for n in _nets(booted, c.r["thread_id"]))


def test_at_the_gate_with_check_in_is_not_a_contradiction(booted):
    """SHP1005 checked in at 09:05: the claim agrees with the record, no hand-off for that reason."""
    c = Chat(booted, "DRV005")
    c.say("I am at the gate", x=dict(intent="CHECK_STATUS", claims_on_site="AT_GATE"),
          ex=[status("SHP1005"), finish("ANSWER_STATUS")])
    assert not row(booted, "SELECT 1 AS x FROM escalations WHERE thread_id=? AND reason_code='CONTRADICTORY_DATA'",
                   (c.r["thread_id"],))


def test_unloading_without_dock_in_escalates(booted):
    """SHP1005 is through the gate but has no dock-in; 'unloading now' contradicts the record."""
    c = Chat(booted, "DRV005")
    c.say("unloading has started", x=dict(intent="CHECK_STATUS", claims_on_site="UNLOADING"),
          ex=[status("SHP1005"), finish("ANSWER_STATUS")])
    got = _open_card(booted, c.r["thread_id"])
    assert got["esc"]["reason_code"] == "CONTRADICTORY_DATA"
    assert "no dock-in" in got["handoff"]["summary"]


# ------------------------------------------------------------------------------------------------ case header

def _card_by_id(conn, facility: str, card_id: str) -> dict:
    return next(c for c in engine.list_cards(conn, facility) if c["card_id"] == card_id)


def test_no_slot_card_carries_the_full_case(booted):
    c = Chat(booted, "DRV015")
    c.say("Evening traffic. ETA 6:30. Can the reefer unload tonight?",
          x=dict(intent="REPORT_DELAY", arrival_time="18:30", delay_reason="TRAFFIC"),
          ex=[search("SHP1015", "18:30", "HIGH"), escalate("NO_FEASIBLE_SLOT", "No reefer dock after 18:30."),
              finish("ESCALATED")])
    got = _open_card(booted, c.r["thread_id"])
    case = _card_by_id(booted, "FAC-JAI-01", got["card"]["card_id"])["case"]
    assert case["load"]["shipment_id"] == "SHP1015" and case["load"]["priority"] == "HIGH"
    assert case["load"]["dock_type"] == "REEFER"
    assert case["driver"]["name"] == "Mohammed Salim" and case["driver"]["phone"]
    assert case["said"]["text"].startswith("Evening traffic")
    assert case["asked"]["arrival_hhmm"] == "18:30"
    assert case["checked"]["options"] == 0 and case["checked"]["slots_rejected"] > 0 and case["checked"]["reasons"]
    assert case["suggested"] and case["reason_code"] == "NO_FEASIBLE_SLOT"
    assert case["messages"][-1]["from"] in ("agent", "system")


def test_every_open_card_kind_has_a_case_with_load_priority(booted):
    """Bootstrapped cards (invalidated bookings, ...) never went through escalate(); they still get the header, with the LOAD's priority separate from the card's urgency."""
    cards = [c for c in engine.list_cards(booted, "FAC-JAI-01") if c["status"] == "OPEN"]
    assert cards, "the bootstrap opens cards"
    for card in cards:
        if card["kind"] == "REPLAN_PROPOSAL":
            assert card["case"] is None          # facility-wide: no single load or driver
            continue
        case = card["case"]
        assert case is not None, card["kind"]
        assert case["driver"]["phone"], card["kind"]
        if card.get("shipment_id"):
            shp = engine.load_shipment(booted, card["shipment_id"])
            assert case["load"]["priority"] == shp["priority_code"], card["kind"]
            assert case["asked"]["arrival_hhmm"], card["kind"]
    assert not [c for c in cards if "candidates" in c["payload"]]       # the seeded critical loads need no card
    card_id = _swap_scenario(booted)["card"]["card_id"]
    swap = next(c for c in engine.list_cards(booted, "FAC-JAI-01") if c["card_id"] == card_id)
    assert swap["case"]["load"]["priority"] == "CRITICAL" and swap["case"]["driver"]["phone"]


def test_case_header_follows_the_live_conversation(booted):
    """Built when read: a message the driver sends after the card opened shows up on the card."""
    c = Chat(booted, "DRV013")
    c.say("Will I be charged detention?", x=dict(intent="OTHER"), ex=[finish("NO_ACTION")])
    card_id = _open_card(booted, c.r["thread_id"])["card"]["card_id"]
    c.say("hello? any update", x=dict(intent="CHECK_STATUS"), ex=[status("SHP1013"), finish("ANSWER_STATUS")])
    case = _card_by_id(booted, "FAC-JAI-01", card_id)["case"]
    assert case["said"]["text"] == "hello? any update"


# ------------------------------------------------------------------------------------------------ hard deadline

def test_model_budget_is_a_wall_clock_deadline():
    """A reply that keeps the connection busy past the budget is abandoned AT the budget, not when it finally
    returns (the HTTP client's own timeout only fires on silence)."""
    import time

    import pytest

    from setuhaul.llm import AgentUnavailable, call_model

    class Trickle:
        def invoke(self, _messages):
            time.sleep(1.5)
            return "late"

    started = time.monotonic()
    with pytest.raises(AgentUnavailable, match="longer than the 0.2 s budget"):
        call_model(Trickle(), [], budget_s=0.2, what="agent")
    assert time.monotonic() - started < 0.6


def test_fast_model_call_returns_its_result():
    from setuhaul.llm import call_model

    class Quick:
        def invoke(self, messages):
            return f"ok {len(messages)}"

    assert call_model(Quick(), [1, 2], budget_s=1, what="agent") == "ok 2"


def test_warm_up_touches_the_one_model_once(monkeypatch):
    from agent_fakes import ScriptedChatModel
    from langchain_core.messages import AIMessage

    from setuhaul import agents

    model = ScriptedChatModel(label="agent", script=[AIMessage(content="ok")])
    built = agents.make_agents(model)
    monkeypatch.setattr(agents, "get_agents", lambda: built)
    out = agents.warm_up()
    assert len(model.seen) == 1                       # the one agent client, warmed once
    assert set(out) == {"agent"} and isinstance(out["agent"], float)


def test_warm_up_without_a_key_is_skipped(monkeypatch):
    from setuhaul import agents

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert "skipped" in agents.warm_up()


# --------------------------------------------------------------------------------------- critical card freshness

def _book(conn, sid: str, dock: str, hhmm: str) -> None:
    shp = engine.load_shipment(conn, sid)
    cons = engine.default_constraints(conn, shp)
    opt = next(o for o in engine.search_options(conn, sid, cons)["options"]
               if o["dock_code"] == dock and o["start_hhmm"] == hhmm)
    assert engine.book_slot(conn, shipment_id=sid, slot_id=opt["slot_id"], cons=cons)["status"] == "BOOKED"


def _swap_scenario(conn):
    """SHP1012 (NORMAL, due 10:55) holds D2 11:00; SHP1014 (CRITICAL) is ready at 10:50 and asks for a person: its
    best free slot (D2 12:00) is 60 min later. The DRIVER_REQUEST card carries the candidates."""
    conn.execute("INSERT INTO eta_updates(eta_update_id, shipment_id, source_type, reported_by_driver_id, "
                 "declared_eta_ts, confidence_code, created_at) VALUES ('ETA-T2','SHP1012','DRIVER_DECLARED','DRV012',"
                 "'2026-08-04T10:55:00+05:30','HIGH','2026-08-04T10:40:00+05:30')")
    cons = engine.default_constraints(conn, engine.load_shipment(conn, "SHP1012"))
    assert engine.book_slot(conn, shipment_id="SHP1012", slot_id="SLOT-JAI-018", cons=cons)["status"] == "BOOKED"
    c = engine.Constraints(eta=engine.clock.parse("2026-08-04T10:50:00+05:30"), source="DRIVER_DECLARED")
    res = engine.escalate(conn, reason_code="DRIVER_REQUEST", shipment_id="SHP1014", driver_id="DRV014",
                          thread_id="THR004", cons=c, search=None, summary="Driver asked for a person.",
                          transcript=None, suggested_action=None, card_kind="DRIVER_REQUEST")
    assert res["card"]["payload"]["candidates"]
    return res


def _critical_card(conn, sid: str) -> dict:
    return next(c for c in engine.list_cards(conn, "FAC-JAI-01")
                if "candidates" in c["payload"] and c["shipment_id"] == sid and c["status"] == "OPEN")


def test_critical_card_redraws_when_other_trucks_take_its_slots(booted):
    """An open critical card says 'best free D2 12:00'. Another NORMAL load then takes both 12:00 slots: the ticker
    redraws the card with the new picture, once, and stays quiet while nothing changes."""
    card_id = _swap_scenario(booted)["card"]["card_id"]
    before = _critical_card(booted, "SHP1014")
    assert before["card_id"] == card_id and (before["payload"]["reference"]["dock_code"],
                                                       before["payload"]["reference"]["start_hhmm"]) == ("D2", "12:00")
    _book(booted, "SHP1013", "D2", "12:00")
    _book(booted, "SHP1006", "D4", "12:00")
    assert engine.refresh_critical_cards(booted, "FAC-JAI-01") == [before["card_id"]]
    card = _critical_card(booted, "SHP1014")
    assert card["card_id"] == before["card_id"] and (card["payload"]["reference"]["dock_code"],
                                                       card["payload"]["reference"]["start_hhmm"]) == ("D2", "13:00")
    by = {f"{c['dock_code']} {c['start_hhmm']}": c for c in card["payload"]["candidates"]}
    assert by["D2 11:00"]["holder"]["shipment_id"] == "SHP1012" and by["D2 11:00"]["approvable"]
    assert by["D2 12:00"]["holder"]["shipment_id"] == "SHP1013"
    events = row(booted, "SELECT COUNT(*) AS n FROM event_log WHERE kind='card.updated'")["n"]
    assert engine.refresh_critical_cards(booted, "FAC-JAI-01") == []          # nothing changed: no redraw
    assert row(booted, "SELECT COUNT(*) AS n FROM event_log WHERE kind='card.updated'")["n"] == events


def test_critical_no_slot_card_carries_the_drivers_limit_and_candidates(booted):
    """A critical driver whose own limit leaves no slot: one NO_FEASIBLE_SLOT card that carries the candidates drawn
    with that same limit (not the morning's facts)."""
    c = Chat(booted, "DRV014")
    c.say("Running late, show me slots before 11:45, reaching 11:25",
          x=dict(intent="REPORT_DELAY", arrival_time="11:25", latest_finish_time="11:45"),
          ex=[search("SHP1014", "11:25", "HIGH", "11:45"), finish("NO_ACTION")])
    assert c.r["stage"] == "ESCALATED"
    no_slot = rows(booted, "SELECT card_id FROM coordinator_cards WHERE shipment_id='SHP1014' "
                           "AND kind='NO_FEASIBLE_SLOT' AND status='OPEN'")
    assert len(no_slot) == 1
    assert not rows(booted, "SELECT card_id FROM coordinator_cards WHERE shipment_id='SHP1014' "
                            "AND kind NOT IN ('NO_FEASIBLE_SLOT')")
    card = _critical_card(booted, "SHP1014")
    assert card["card_id"] == no_slot[0]["card_id"] and "approve_move" in {a["id"] for a in card["payload"]["actions"]}
    assert card["payload"]["constraints"]["latest_finish"].startswith("2026-08-04T11:45")
    header = next(x for x in engine.list_cards(booted, "FAC-JAI-01") if x["card_id"] == no_slot[0]["card_id"])["case"]
    assert header["asked"]["latest_finish_hhmm"] == "11:45"       # the hand-off's limit, not "no finish limit"
