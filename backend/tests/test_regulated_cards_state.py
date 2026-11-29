"""Review fixes: regulated loads escalate (D12), escalation cards carry the real reason, GET /api/driver/state is
read-only after the day's first call. Fake models, no network."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai
import pytest
from agent_fakes import Chat, appointments_snapshot, check, escalate, finish, read_result, search
from test_server import DRIVER, client, sign_in  # noqa: F401  (client is a fixture)

from setuhaul import agent, engine
from setuhaul.agents import decision
from setuhaul.agents.assistant import TurnReport
from setuhaul.agents.decision import DecisionView
from setuhaul.db import row, rows
from setuhaul.rules import regulated_match


@pytest.fixture(autouse=True)
def traces(monkeypatch, tmp_path):
    monkeypatch.setenv("SETUHAUL_TRACE_DIR", str(tmp_path / "traces"))


def make_hazardous(conn, sid="SHP1006"):
    conn.execute("UPDATE shipments SET product_category='Hazardous chemicals' WHERE shipment_id=?", (sid,))


def delay(c: Chat, ex):
    return c.say("Traffic after Shahpura. Reaching around 11:20.",
                 x=dict(intent="REPORT_DELAY", arrival_time="11:20", approximate=True, delay_reason="TRAFFIC"), ex=ex)


def esc_row(conn, sid="SHP1006"):
    return row(conn, "SELECT * FROM escalations WHERE shipment_id=? ORDER BY created_at DESC, rowid DESC", (sid,))


def trace_steps(conn, thread_id):
    return [(r["step"], json.loads(r["detail_json"])) for r in
            rows(conn, "SELECT step, detail_json FROM agent_traces WHERE thread_id=? ORDER BY rowid", (thread_id,))]


# ------------------------------------------------------------------------------------------------ 1 regulated loads

def test_category_list_is_configurable_and_has_no_demo_load():
    assert regulated_match("Hazardous chemicals") == "hazardous"
    assert regulated_match("LPG gas cylinders") == "gas cylinder"
    for ok in ("Medical devices", "Hospital consumables", "Frozen foods", "Dairy products", "Auto components", None):
        assert regulated_match(ok) is None


def test_seed_has_no_regulated_load(booted):
    cats = [r["product_category"] for r in rows(booted, "SELECT DISTINCT product_category FROM shipments")]
    assert [c for c in cats if regulated_match(c)] == []


def test_regulated_category_escalates_even_if_the_agent_offers(booted):
    make_hazardous(booted)
    before = appointments_snapshot(booted)
    c = Chat(booted, "DRV006")
    delay(c, [check("SHP1006", "11:20", "LOW"), search("SHP1006", "11:20", "LOW", "none"), finish("OFFER_OPTIONS")])
    assert c.r["stage"] == "WITH_COORDINATOR" and not [m for m in c.r["messages"] if m["kind"] == "options"]
    e = esc_row(booted)
    assert e["reason_code"] == "REGULATED_LOAD"
    assert row(booted, "SELECT kind FROM coordinator_cards WHERE escalation_id=?", (e["escalation_id"],))["kind"] \
        == "DRIVER_REQUEST"
    assert appointments_snapshot(booted) == before                      # zero bookings, nothing moved
    assert c.r["active_offer_id"] is None and c.r["pending_confirmation"] is None
    assert [d["rule"] for s, d in trace_steps(booted, c.r["thread_id"]) if s == "safety_net"] \
        == ["REGULATED_LOAD must escalate"]
    brief = read_result(c.f.model.seen[1])
    assert brief["facts"]["regulated_load"] is True


def test_agent_that_escalates_itself_opens_one_card(booted):
    make_hazardous(booted)
    c = Chat(booted, "DRV006")
    delay(c, [escalate("REGULATED_LOAD", "Hazardous chemicals load."), finish("ESCALATED")])
    assert c.r["stage"] == "WITH_COORDINATOR"
    assert len(rows(booted, "SELECT 1 FROM escalations WHERE shipment_id='SHP1006'")) == 1
    assert not [s for s, _ in trace_steps(booted, c.r["thread_id"]) if s == "safety_net"]


def test_regulated_keep_current_is_overridden_too(booted):
    make_hazardous(booted)
    c = Chat(booted, "DRV006")
    delay(c, [check("SHP1006", "11:20", "LOW"), finish("KEEP_CURRENT")])
    assert esc_row(booted)["reason_code"] == "REGULATED_LOAD"


def test_non_regulated_shp1006_unaffected(booted):
    c = Chat(booted, "DRV006")
    delay(c, [check("SHP1006", "11:20", "LOW"), search("SHP1006", "11:20", "LOW"), finish("ASK_DRIVER", "latest_finish")])
    assert c.r["stage"] == "CLARIFY_DELAY" and esc_row(booted) is None
    brief = read_result(c.f.model.seen[1])
    assert brief["facts"]["regulated_load"] is False


def test_driver_says_gas_cylinders_sets_flag_and_escalates(booted):
    c = Chat(booted, "DRV006")
    c.say("Late by 30 min, carrying gas cylinders",
          x=dict(intent="REPORT_DELAY", delay_minutes=30, regulated_cargo_mentioned=True), ex=[finish("NO_ACTION")])
    assert c.r["stage"] == "WITH_COORDINATOR" and esc_row(booted)["reason_code"] == "REGULATED_LOAD"
    brief = read_result(c.f.model.seen[1])
    assert brief["facts"]["regulated_load"] is True and brief["extraction"]["regulated_cargo_mentioned"] is True


def _view(**kw):
    base = dict(focus="SHP1006", own_ids=frozenset({"SHP1006"}), active_ids=("SHP1006",), owned=False,
                no_shipment=False, stage="CLARIFY_DELAY", open_question=None, driver_eta_known=True,
                latest_finish_known=True, asked_finish=True, nets_due=False, regulated=True)
    return DecisionView(**{**base, **kw})


@pytest.mark.parametrize("d", ["OFFER_OPTIONS", "KEEP_CURRENT"])
def test_validator_rejects_offer_or_keep_for_regulated_load(d):
    opts = {"search": {"options": [{"slot_id": "S"}]}, "shipment_id": "SHP1006", "offer_id": "OFR-1"}
    s = SimpleNamespace(own={"SHP1006": {"order_reference": "ORD-1"}}, searches=[opts],
                        checks=[{"shipment_id": "SHP1006", "fits": True}], escalation=None, status_reads=[])
    assert not decision.validate(TurnReport(decision=d), _view(), s).ok
    assert decision.validate(TurnReport(decision=d), _view(regulated=False), s).ok
    assert decision.validate(TurnReport(decision=d), _view(nets_due=True), s).ok   # nets win (orchestrator path)


def test_book_tap_on_stale_offer_for_regulated_load_goes_only_through_the_gate(booted):
    c = Chat(booted, "DRV006")
    delay(c, [check("SHP1006", "11:20", "LOW"), search("SHP1006", "11:20", "LOW"), finish("ASK_DRIVER", "latest_finish")])
    c.say("No time limit", x=dict(intent="REPORT_DELAY", no_finish_constraint=True),
          ex=[search("SHP1006", "11:20", "LOW", "none"), finish("OFFER_OPTIONS")])
    offer = c.offer()
    make_hazardous(booted)
    c.book(0, offer)
    steps = trace_steps(booted, c.r["thread_id"])
    books = [d for s, d in steps if s in ("book", "book_refused")]
    assert books and all(d["via"] == "book_button" for d in books)       # the gate is the only booking path
    assert len([s for s, _ in steps if s == "book"]) <= 1


# ------------------------------------------------------------------------------------------------ 2 card reasons

CARD_CASES = [
    ("DRIVER_REQUEST", "driver asked for the coordinator"),
    ("CANCEL_REQUEST", "driver asked to cancel"),
    ("PENALTY_OR_COMPENSATION", "penalty or compensation question"),
    ("CONTRADICTORY_DATA", "details don't match our records"),
    ("REGULATED_LOAD", "regulated load needs a coordinator"),
    ("OTHER", "driver needs a coordinator"),
]


@pytest.mark.parametrize("code,words", CARD_CASES)
def test_card_shows_the_real_reason(booted, code, words):
    c = Chat(booted, "DRV006")
    c.say("Who pays the penalty?", x=dict(intent="OTHER"), ex=[escalate(code, "Driver needs help."),
                                                               finish("ESCALATED")])
    card = row(booted, "SELECT c.* FROM coordinator_cards c JOIN escalations e USING(escalation_id) "
                       "WHERE e.shipment_id='SHP1006' AND e.reason_code=?", (code,))
    p = json.loads(card["payload_json"])
    assert card["kind"] == "DRIVER_REQUEST" and card["title"] == f"SHP1006 · {words}"
    assert p["reason_code"] == code and p["flags"][0] == {"text": f"Reason: {words}", "warn": True}
    if code in ("REGULATED_LOAD", "CONTRADICTORY_DATA", "PENALTY_OR_COMPENSATION"):
        assert card["priority_code"] in ("HIGH", "CRITICAL")


def test_agent_failure_card_reason(booted):
    c = Chat(booted, "DRV006")
    c.say("Reaching 11:20", x=dict(intent="REPORT_DELAY", arrival_time="11:20"),
          ex=[openai.APITimeoutError(request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"))])
    card = row(booted, "SELECT * FROM coordinator_cards WHERE kind='AGENT_FAILURE'")
    p = json.loads(card["payload_json"])
    assert card["title"] == "SHP1006 · the assistant could not process the message"
    assert p["reason_code"] == "AGENT_FAILURE" and p["flags"][0]["warn"] is True


def test_safety_and_no_slot_cards_keep_their_titles(booted):
    c = Chat(booted, "DRV013")
    c.say("my truck is on fire", x=dict(intent="SAFETY", safety_concern="fire"), ex=[finish("NO_ACTION")])
    card = row(booted, "SELECT * FROM coordinator_cards WHERE kind='SAFETY'")
    assert card["title"] == "SHP1013 · safety concern from the driver" and card["priority_code"] == "CRITICAL"
    assert json.loads(card["payload_json"])["reason_code"] == "SAFETY"


# ------------------------------------------------------------------------------------------------ 3 read-only state

def snapshot(conn, thread_id, trace_dir: Path):
    jl = sorted(trace_dir.glob("*.jsonl")) if trace_dir.exists() else []
    return {
        "traces": row(conn, "SELECT COUNT(*) AS n FROM agent_traces")["n"],
        "jsonl": sum(f.stat().st_size for f in jl),
        "msgs": row(conn, "SELECT COUNT(*) AS n FROM chat_messages")["n"],
        "state": row(conn, "SELECT stage, shipment_id, data_json, updated_at FROM conversation_state "
                           "WHERE thread_id=?", (thread_id,)),
        "cards": row(conn, "SELECT COUNT(*) AS n FROM coordinator_cards")["n"],
        "threads": row(conn, "SELECT COUNT(*) AS n FROM chat_threads")["n"],
    }


def test_start_or_resume_is_read_only_after_the_first_call(booted, tmp_path):
    tdir = tmp_path / "traces"
    threads = row(booted, "SELECT COUNT(*) AS n FROM chat_threads")["n"]
    first = agent.start_or_resume(booted, "DRV006")
    assert len(first["messages"]) == 1 and first["messages"][0]["from"] == "agent"
    assert row(booted, "SELECT COUNT(*) AS n FROM chat_threads")["n"] == threads + 1
    snap = snapshot(booted, first["thread_id"], tdir)
    assert snap["traces"] > 0                                           # the creation turn was traced once
    for _ in range(3):
        again = agent.start_or_resume(booted, "DRV006")
        assert again == {**first, "new_message_ids": []}                # stage / strip / messages / chips identical
        assert snapshot(booted, first["thread_id"], tdir) == snap
    assert row(booted, "SELECT COUNT(*) AS n FROM chat_threads")["n"] == threads + 1


def test_get_driver_state_twice_is_read_only(client, tmp_path, monkeypatch):
    from setuhaul import db
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-used")
    sign_in(client, DRIVER)
    with db.connection() as conn:
        threads = row(conn, "SELECT COUNT(*) AS n FROM chat_threads")["n"]
    r1 = client.get("/api/driver/state").json()
    assert len(r1["messages"]) == 1
    with db.connection() as conn:
        snap = snapshot(conn, r1["thread_id"], tmp_path / "traces")
        assert snap["threads"] == threads + 1
    r2 = client.get("/api/driver/state").json()
    r3 = client.get("/api/driver/state").json()
    assert r2 == r3 and r2 == {**r1, "new_message_ids": []}
    with db.connection() as conn:
        assert snapshot(conn, r1["thread_id"], tmp_path / "traces") == snap


@pytest.mark.parametrize("category,expected", [
    ("Hazardous chemicals", "hazardous"),
    ("Industrial chemicals", "chemical"),
    ("Explosives", "explosive"),
    ("Firearms", "firearm"),
    ("Arms and ammunition", "arms"),
    ("Farm produce", None),
    ("Farms equipment", None),
    ("Medical devices", None),
    ("Pharmaceuticals", None),
    ("Dairy products", None),
    (None, None),
])
def test_regulated_match_uses_word_boundaries(category, expected):
    from setuhaul.rules import regulated_match
    assert regulated_match(category) == expected
