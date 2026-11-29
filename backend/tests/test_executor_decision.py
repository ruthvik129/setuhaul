"""The agent's decision (finish_turn) is authoritative; code validates it (agents/decision.py) against the tools' results.

A rejected decision goes back to the agent once with the reason; a second rejection hands the case off with an
AGENT_FAILURE card. Hard safety nets override the decision and never consume the retry. Nothing here can book:
every turn asserts the appointments table is unchanged.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from agent_fakes import Chat, appointments_snapshot, check, escalate, finish, search, status

from setuhaul import clock, engine
from setuhaul.agents.decision import DecisionView, validate
from setuhaul.agents.assistant import TurnReport
from setuhaul.db import row, rows


@pytest.fixture(autouse=True)
def traces(monkeypatch, tmp_path):
    monkeypatch.setenv("SETUHAUL_TRACE_DIR", str(tmp_path / "traces"))


def no_booking(conn, before) -> None:
    assert appointments_snapshot(conn) == before
    assert row(conn, "SELECT COUNT(*) AS n FROM appointments WHERE booking_source='DRIVER_CHAT' "
                     "AND length(appointment_id) > 8")["n"] == 0


def trace(conn, c, step) -> list[dict]:
    return [json.loads(r["detail_json"]) for r in rows(
        conn, "SELECT detail_json FROM agent_traces WHERE thread_id=? AND step=? ORDER BY trace_id",
        (c.r["thread_id"], step))]


def cards(conn, c, kind=None) -> list[dict]:
    return [r for r in rows(conn, "SELECT * FROM coordinator_cards ORDER BY created_at")
            if json.loads(r["payload_json"]).get("thread_id") == c.r["thread_id"] and kind in (None, r["kind"])]


# ------------------------------------------------------------------------------------------------ turns

def test_offer_without_a_search_is_retried(booted):
    before = appointments_snapshot(booted)
    c = Chat(booted, "DRV006")
    c.say("Reaching 11:20, no time limit", x=dict(intent="REPORT_DELAY", arrival_time="11:20",
                                                  no_finish_constraint=True),
          ex=[finish("OFFER_OPTIONS"), search("SHP1006", "11:20", "HIGH", "none"), finish("OFFER_OPTIONS")])
    assert c.r["stage"] == "OFFERED"
    steps = trace(booted, c, "execute")[-1]["steps"]
    assert any("OFFER requires a search with options for SHP1006" in (s.get("rejected") or "") for s in steps)
    no_booking(booted, before)


def test_offer_for_a_different_load_twice_hands_off(booted):
    before = appointments_snapshot(booted)
    c = Chat(booted, "DRV004")
    c.say("I will be late by 45 minutes.", x=dict(intent="REPORT_DELAY", delay_minutes=45),
          ex=[finish("ASK_DRIVER", "shipment")])
    c.act({"type": "select_shipment", "shipment_id": "SHP1020"}, ex=[finish("ASK_DRIVER", "confirm_eta")])
    c.say("yes", x=dict(intent="AFFIRM"),
          ex=[search("SHP1020", "18:45", "MEDIUM"), finish("OFFER_OPTIONS", shipment_id="SHP1004"),
              finish("OFFER_OPTIONS", shipment_id="SHP1004")])
    assert c.r["stage"] == "WITH_COORDINATOR" and "can't process that right now" in c.last()
    assert len(cards(booted, c, "AGENT_FAILURE")) == 1
    no_booking(booted, before)


def test_keep_when_the_slot_does_not_fit_is_retried(booted):
    before = appointments_snapshot(booted)
    c = Chat(booted, "DRV006")
    c.say("Reaching 11:20 because of traffic", x=dict(intent="REPORT_DELAY", arrival_time="11:20"),
          ex=[check("SHP1006", "11:20", "HIGH"), finish("KEEP_CURRENT"), search("SHP1006", "11:20", "HIGH"),
              finish("ASK_DRIVER", "latest_finish")])
    assert c.r["stage"] == "CLARIFY_DELAY" and "finished by" in c.last()
    no_booking(booted, before)


def test_ask_for_a_field_the_database_has_is_retried(booted):
    before = appointments_snapshot(booted)
    c = Chat(booted, "DRV012")
    c.say("Tyre repaired. I can reach 11:10.", x=dict(intent="REPORT_DELAY", arrival_time="11:10"),
          ex=[search("SHP1012", "11:10", "HIGH"), finish("ASK_DRIVER", "latest_finish"), finish("OFFER_OPTIONS")])
    assert c.r["stage"] == "OFFERED" and "13:30" in c.offer()["text"]
    no_booking(booted, before)


def test_recording_the_eta_keeps_the_seeded_finish_limit(booted):
    """F7 at the source: the driver_exceptions row recording the ETA inherits the limit the database holds."""
    shp = engine.load_shipment(booted, "SHP1012")
    assert engine.default_constraints(booted, shp).latest_finish == clock.parse("2026-08-04T13:30:00+05:30")
    c = Chat(booted, "DRV012")
    c.say("Tyre repaired. I can reach 11:10.", x=dict(intent="REPORT_DELAY", arrival_time="11:10"),
          ex=[search("SHP1012", "11:10", "HIGH"), finish("OFFER_OPTIONS")])
    rows_ = [r for r in booted.execute("SELECT * FROM driver_exceptions WHERE shipment_id='SHP1012' "
                                       "ORDER BY reported_at, exception_id")]
    new = next(r for r in rows_ if r["thread_id"] == c.r["thread_id"])
    assert new["latest_acceptable_ts"] and new["latest_acceptable_ts"].endswith("13:30:00+05:30")
    assert engine.default_constraints(booted, shp).latest_finish == clock.parse("2026-08-04T13:30:00+05:30")


def test_an_explicit_no_limit_answer_still_clears_the_finish_limit(booted):
    c = Chat(booted, "DRV012")
    c.say("Tyre repaired. I can reach 11:10, no time limit.",
          x=dict(intent="REPORT_DELAY", arrival_time="11:10", no_finish_constraint=True),
          ex=[search("SHP1012", "11:10", "HIGH", "none"), finish("OFFER_OPTIONS")])
    shp = engine.load_shipment(booted, "SHP1012")
    assert engine.default_constraints(booted, shp).latest_finish is None


def test_escalated_without_the_tool_twice_hands_off(booted):
    before = appointments_snapshot(booted)
    c = Chat(booted, "DRV012")
    c.say("hmm", x=dict(intent="OTHER"), ex=[finish("ESCALATED"), finish("ESCALATED")])
    assert c.r["stage"] == "WITH_COORDINATOR"
    assert [k["kind"] for k in cards(booted, c)] == ["AGENT_FAILURE"]
    no_booking(booted, before)


def test_retry_succeeds_after_escalated_without_the_tool(booted):
    before = appointments_snapshot(booted)
    c = Chat(booted, "DRV012")
    c.say("hmm", x=dict(intent="OTHER"), ex=[finish("ESCALATED"), escalate("DRIVER_REQUEST"), finish("ESCALATED")])
    assert c.r["stage"] == "WITH_COORDINATOR"
    assert [k["kind"] for k in cards(booted, c)] == ["DRIVER_REQUEST"]
    no_booking(booted, before)


def test_second_rejection_is_traced_and_the_card_stays_open(booted):
    before = appointments_snapshot(booted)
    c = Chat(booted, "DRV006")
    c.say("hmm", x=dict(intent="OTHER"), ex=[finish("KEEP_CURRENT"), finish("KEEP_CURRENT")])
    (rej,) = trace(booted, c, "decision_rejected")
    assert "the current slot does not fit" in rej["reason"]
    (card,) = cards(booted, c, "AGENT_FAILURE")
    assert card["status"] == "OPEN"
    no_booking(booted, before)


def test_open_question_must_be_asked(booted):
    before = appointments_snapshot(booted)
    c = Chat(booted, "DRV013")
    c.say("I am late by one hour.", x=dict(intent="REPORT_DELAY", delay_minutes=60),
          ex=[finish("NO_ACTION"), finish("ASK_DRIVER", "confirm_eta")])
    assert c.r["stage"] == "CLARIFY_DELAY" and "11:00" in c.last()
    no_booking(booted, before)


def test_nets_win_without_consuming_the_retry(booted):
    before = appointments_snapshot(booted)
    c = Chat(booted, "DRV012")
    c.say("there has been an accident", x=dict(intent="SAFETY", safety_concern="accident"),
          ex=[finish("OFFER_OPTIONS")])                          # one scripted report: a retry would overrun
    assert c.r["stage"] == "ESCALATED" and len(cards(booted, c, "SAFETY")) == 1
    assert not trace(booted, c, "decision_rejected")
    no_booking(booted, before)


def test_status_answer_needs_the_status_tool(booted):
    c = Chat(booted, "DRV012")
    c.say("what is my slot?", x=dict(intent="OTHER"),            # not read as a status question: nothing prefetched
          ex=[finish("ANSWER_STATUS"), status("SHP1012"), finish("ANSWER_STATUS")])
    assert "SHP1012" in c.last()


# ------------------------------------------------------------------------------------------------ rules 1-9

def view(**kw) -> DecisionView:
    base = dict(focus="SHP1", own_ids=frozenset({"SHP1", "SHP2"}), active_ids=("SHP1",), owned=False,
                no_shipment=False, stage="NEW", open_question=None, driver_eta_known=True,
                latest_finish_known=False, asked_finish=False, nets_due=False)
    return DecisionView(**{**base, **kw})


def stub(**kw) -> SimpleNamespace:
    base = dict(own={"SHP1": {"order_reference": "ORD-1"}, "SHP2": {"order_reference": "ORD-2"}}, searches=[],
                checks=[], status_reads=[], escalation=None)
    return SimpleNamespace(**{**base, **kw})


def found(sid="SHP1", options=(1,), offer_id="OFR-1") -> dict:
    return {"shipment_id": sid, "offer_id": offer_id, "search": {"options": list(options)}}


def rep(decision, ask=None, **kw) -> TurnReport:
    return TurnReport(decision=decision, ask=ask, **kw)


@pytest.mark.parametrize("report_, v, s, ok, why", [
    (rep("NO_ACTION"), view(nets_due=True), stub(), True, None),                                   # 0
    (rep("OFFER_OPTIONS", shipment_id="SHP9"), view(), stub(), False, "not one of the driver's loads"),   # 1
    (rep("NO_ACTION"), view(), stub(escalation={"kind": "X"}), False, "must be ESCALATED"),        # 2
    (rep("ESCALATED"), view(), stub(), False, "requires the escalate tool"),                       # 2
    (rep("NO_ACTION"), view(open_question="confirm_eta"), stub(), False, "confirm_eta question is open"),   # 3
    (rep("ASK_DRIVER", "confirm_eta"), view(open_question="confirm_eta"), stub(), True, None),     # 3
    (rep("NO_ACTION"), view(focus=None, active_ids=("SHP1", "SHP2")), stub(), False, "ask which one"),   # 4
    (rep("OFFER_OPTIONS"), view(), stub(), False, "OFFER requires a search with options for SHP1"),   # 5
    (rep("OFFER_OPTIONS"), view(), stub(searches=[found()]), True, None),                          # 5
    (rep("OFFER_OPTIONS"), view(owned=True), stub(searches=[found()]), False, "OFFER requires"),   # 5
    (rep("KEEP_CURRENT"), view(), stub(checks=[{"shipment_id": "SHP1", "fits": False}]), False, "does not fit"),
    (rep("KEEP_CURRENT"), view(), stub(checks=[{"shipment_id": "SHP1", "fits": True}]), True, None),     # 6
    (rep("ASK_DRIVER", "arrival"), view(), stub(), False, "already known"),                         # 7
    (rep("ASK_DRIVER", "latest_finish"), view(latest_finish_known=True), stub(), False, "already known"),   # 7
    (rep("ASK_DRIVER", "option_choice"), view(stage="NEW"), stub(), False, "no options on screen"),  # 7
    (rep("ASK_DRIVER", "shipment"), view(), stub(), False, "already known"),                        # 7
    (rep("ANSWER_STATUS"), view(), stub(), False, "get_booking_status"),                            # 8
    (rep("ANSWER_STATUS"), view(), stub(status_reads=["SHP1"]), True, None),                        # 8
    (rep("NO_ACTION"), view(), stub(searches=[found()]), False, "your tools found options"),         # 9
    (rep("NO_ACTION"), view(), stub(checks=[{"shipment_id": "SHP1", "fits": True}]), False, "decide OFFER"),  # 9
])
def test_validate_rules(report_, v, s, ok, why):
    out = validate(report_, v, s)
    assert out.ok is ok
    if why:
        assert why in (out.reason or "")


def test_ask_requires_a_field_only_for_ask_driver():
    with pytest.raises(ValueError):
        rep("ASK_DRIVER")
    with pytest.raises(ValueError):
        rep("OFFER_OPTIONS", "arrival")
