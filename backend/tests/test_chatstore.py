"""ConversationStore contract on SQLite: state round trip, message order and payload, duplicate window across threads,
OFFERED list, the column split between the turn, the sweep and the confirmation, the single-winner confirmation
consume, and the transcript."""

from __future__ import annotations

import json
import threading
from datetime import timedelta

import pytest

from setuhaul import clock, db
from setuhaul.chat.store import ChatMessage, ConvState, store as make_store
from setuhaul.db import row

PC = {"token": "tok-1", "offer_id": "OFR-1", "slot_id": "S1", "dock_code": "D4", "start_hhmm": "12:00",
      "end_hhmm": "13:00", "armed_at": "2026-08-04T10:42:00+05:30", "expires_at": "2026-08-04T10:47:00+05:30"}


@pytest.fixture
def st(conn):
    return make_store(conn)


def new_thread(st, tid="THR-T1", driver="DRV006", stage="NEW", data=None) -> ConvState:
    ts = clock.iso(clock.now())
    s = ConvState(tid, driver, stage, "SHP1006", data if data is not None else {"facts": {"SHP1006": {"eta": "x"}}},
                  opened_at=ts, updated_at=ts)
    st.create(s)
    return s


def msg(tid, mid, sender, text, *, minutes=0, **kw) -> ChatMessage:
    return ChatMessage(mid, tid, sender, text, clock.iso(clock.now() + timedelta(minutes=minutes)), **kw)


def test_state_round_trip(st):
    s = new_thread(st, data={"offer_id": "OFR-1", "pending": {"kind": "arrival"}})
    got = st.load("THR-T1")
    assert (got.driver_id, got.stage, got.shipment_id) == ("DRV006", "NEW", "SHP1006")
    assert got.data == {"offer_id": "OFR-1", "pending": {"kind": "arrival"}} and got.sweep == {}
    got.stage, got.data["offers"] = "OFFERED", 1
    st.save(got)
    again = st.load("THR-T1")
    assert again.stage == "OFFERED" and again.data["offers"] == 1 and again.opened_at == s.opened_at
    assert st.today_thread("DRV006", clock.iso(clock.now())[:10]) == "THR-T1"
    assert st.today_thread("DRV006", "2020-01-01") is None and st.load("THR-NOPE") is None


def test_seeded_threads_are_not_conversations(st):
    """THR001 is a supplied chat_threads row of DRV006 on the demo day; it has no conversation_state."""
    assert st.load("THR001") is None and st.today_thread("DRV006", clock.iso(clock.now())[:10]) is None


def test_no_shipment_round_trips_as_none(st):
    st.create(ConvState("THR-NS", "DRV006", "NO_SHIPMENT", None, {}, opened_at=clock.iso(clock.now())))
    assert st.load("THR-NS").shipment_id is None


def test_message_order_payload_and_columns(st, conn):
    new_thread(st)
    st.append(msg("THR-T1", "M2", "AGENT", "second", minutes=1))
    st.append(msg("THR-T1", "M1", "DRIVER", "first", external_id="client-1"))
    conn.execute("INSERT INTO offer_log(offer_id, thread_id, shipment_id, options_json, constraints_json, as_of) "
                 "VALUES ('OFR-1','THR-T1','SHP1006',?, '{}', ?)",
                 (json.dumps([{"slot_id": "S1", "dock_code": "D4"}]), "2026-08-04T10:40:00+05:30"))
    st.append(msg("THR-T1", "M3", "AGENT", "options", minutes=2, kind="options", payload={"offer_id": "OFR-1"}))
    st.append(msg("THR-T1", "M4", "DRIVER", "dup", minutes=3, is_duplicate=True))
    got = st.messages("THR-T1")
    assert [m.id for m in got] == ["M1", "M2", "M3"]                      # time order, duplicates excluded
    assert got[2].kind == "options" and got[2].parsed_intent == "OFFER_OPTIONS"
    assert got[2].payload == {"options": [{"slot_id": "S1", "dock_code": "D4"}], "offer_id": "OFR-1",
                              "as_of_hhmm": "10:40"}                      # rebuilt from the linked offer
    assert row(conn, "SELECT chat_message_id FROM offer_log WHERE offer_id='OFR-1'")["chat_message_id"] == "M3"
    assert got[0].kind == "text" and got[0].external_id == "client-1" and len({m.seq for m in got}) == 3
    raw = row(conn, "SELECT * FROM chat_messages WHERE chat_message_id='M1'")
    assert (raw["sender_type"], raw["external_message_id"], raw["is_duplicate"]) == ("DRIVER", "client-1", 0)
    assert row(conn, "SELECT is_duplicate FROM chat_messages WHERE chat_message_id='M4'")["is_duplicate"] == 1
    st.update_message("THR-T1", "M1", parsed_intent="REPORT_DELAY", requires_review=True,
                      extracted_eta="2026-08-04T11:20:00+05:30")
    first = next(m for m in st.messages("THR-T1") if m.id == "M1")
    assert (first.parsed_intent, first.requires_review, first.extracted_eta) == \
        ("REPORT_DELAY", True, "2026-08-04T11:20:00+05:30")
    assert st.transcript("THR-T1")[0] == {"from": "driver", "ts": got[0].ts, "text": "first"}
    with pytest.raises(ValueError):
        st.update_message("THR-T1", "M1", text="rewritten")


def test_message_kind_is_derived_from_the_intent(st):
    new_thread(st)
    st.append(msg("THR-T1", "A1", "AGENT", "which load?", kind="pick_load"))
    st.append(msg("THR-T1", "A2", "AGENT", "passed on", parsed_intent="HANDOFF"))
    st.append(msg("THR-T1", "A3", "AGENT", "thanks", parsed_intent="ON_TIME"))
    st.append(msg("THR-T1", "O1", "OPERATIONS", "calling you"))
    assert [(m.kind, m.parsed_intent) for m in st.messages("THR-T1")] == \
        [("pick_load", "ASK_SHIPMENT"), ("handoff", "HANDOFF"), ("text", "ON_TIME"), ("text", None)]


def test_duplicate_window_spans_threads_and_skips_answers(st):
    new_thread(st, "THR-A")
    new_thread(st, "THR-B")
    window = timedelta(minutes=5)
    st.append(msg("THR-A", "M1", "DRIVER", "Reaching 11:20 because of traffic", minutes=-2))
    now = clock.now()
    assert st.find_duplicate("DRV006", "  reaching 11:20   because of TRAFFIC", now, window) == "M1"
    assert st.find_duplicate("DRV012", "Reaching 11:20 because of traffic", now, window) is None
    assert st.find_duplicate("DRV006", "Reaching 11:20 because of traffic", now + timedelta(minutes=4), window) is None
    assert st.find_duplicate("DRV006", "Reaching 11:20 because of traffic", now - timedelta(minutes=3), window) is None
    st.append(msg("THR-B", "M2", "DRIVER", "no", minutes=-1))
    assert st.find_duplicate("DRV006", "no", now, window) == "M2"
    st.append(msg("THR-B", "M3", "AGENT", "Which one?"))                   # a short reply after a new question
    assert st.find_duplicate("DRV006", "no", now, window) is None


def test_a_flagged_duplicate_is_not_matched_again(st):
    new_thread(st)
    st.append(msg("THR-T1", "M1", "DRIVER", "late by an hour", minutes=-3, is_duplicate=True))
    assert st.find_duplicate("DRV006", "late by an hour", clock.now(), timedelta(minutes=5)) is None


def test_offered_threads_follow_the_stage(st):
    s = new_thread(st, "THR-O")
    assert "THR-O" not in st.offered_threads()
    s.stage = "OFFERED"
    st.save(s)
    assert "THR-O" in st.offered_threads()
    s.stage = "CONFIRMED"
    st.save(s)
    assert "THR-O" not in st.offered_threads()
    assert st.latest_thread_for_shipment("DRV006", "SHP1006") == "THR-O"
    assert st.latest_thread_for_shipment("DRV012", "SHP1006") is None      # another driver's load


def test_turn_save_and_sweep_write_different_columns(st, conn):
    s = new_thread(st, stage="OFFERED")
    st.set_sweep_fields("THR-T1", {"nudged_offer_id": "OFR-1", "stalled_card": {"card_id": "C1", "offer_id": "OFR-1"}})
    s.data["offers"] = 2                                                   # a turn that loaded before the sweep ran
    st.save(s)
    got = st.load("THR-T1")
    assert got.sweep == {"nudged_offer_id": "OFR-1", "stalled_card": {"card_id": "C1", "offer_id": "OFR-1"}}
    assert got.data == {"facts": {"SHP1006": {"eta": "x"}}, "offers": 2}
    st.set_sweep_fields("THR-T1", {"stalled_card": None})                  # None removes
    assert "stalled_card" not in st.load("THR-T1").sweep
    r = row(conn, "SELECT data_json, sweep_json, pending_json FROM conversation_state WHERE thread_id='THR-T1'")
    assert "nudged" not in r["data_json"] and "offers" not in r["sweep_json"] and r["pending_json"] is None


def test_sweep_from_a_second_connection_survives_a_turn_save(st, db_path):
    new_thread(st, stage="OFFERED")
    turn_view = st.load("THR-T1")
    with db.connection(db_path) as other_conn:
        other = make_store(other_conn)
        other.set_sweep_fields("THR-T1", {"nudged_offer_id": "OFR-9", "nudged_at": "2026-08-04T10:50:00+05:30"})
        other.append(msg("THR-T1", "N1", "AGENT", "nudge"))
    turn_view.stage, turn_view.data["x"] = "CONFIRMED", 1
    st.save(turn_view)
    got = st.load("THR-T1")
    assert got.sweep == {"nudged_offer_id": "OFR-9", "nudged_at": "2026-08-04T10:50:00+05:30"} and got.data["x"] == 1
    assert "THR-T1" not in st.offered_threads() and [m.id for m in st.messages("THR-T1")] == ["N1"]


def test_set_sweep_fields_on_an_unknown_thread_is_a_no_op(st):
    st.set_sweep_fields("THR-NOPE", {"stalled_card": {"card_id": "C"}})
    assert st.load("THR-NOPE") is None


def test_confirmation_is_taken_once(st):
    s = new_thread(st, stage="OFFERED")
    st.arm_confirmation("THR-T1", PC)
    assert st.peek_confirmation("THR-T1") == PC
    st.save(s)                                                              # the turn's save never touches it
    assert "pending_confirmation" not in st.load("THR-T1").data and st.peek_confirmation("THR-T1") == PC
    assert st.take_confirmation("THR-T1") == PC
    assert st.take_confirmation("THR-T1") is None and st.peek_confirmation("THR-T1") is None


def test_wrong_token_leaves_the_confirmation_in_place(st):
    new_thread(st, stage="OFFERED")
    assert st.take_confirmation_if("THR-T1", "tok-1") == (None, False)
    st.arm_confirmation("THR-T1", PC)
    assert st.take_confirmation_if("THR-T1", "wrong") == (PC, False)
    assert st.take_confirmation_if("THR-T1", "") == (PC, False)
    assert st.peek_confirmation("THR-T1") == PC
    assert st.take_confirmation_if("THR-T1", "tok-1") == (PC, True)
    assert st.take_confirmation_if("THR-T1", "tok-1") == (None, False)
    st.arm_confirmation("THR-T1", PC)
    st.clear_confirmation("THR-T1")
    assert st.peek_confirmation("THR-T1") is None


def _race(n, fn):
    barrier, out = threading.Barrier(n), []

    def run():
        barrier.wait()
        out.append(fn())

    threads = [threading.Thread(target=run) for _ in range(n)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return out


def test_concurrent_connections_take_the_token_exactly_once(st, db_path):
    new_thread(st, stage="OFFERED")
    st.arm_confirmation("THR-T1", PC)

    def tap():
        with db.connection(db_path) as c:
            return make_store(c).take_confirmation_if("THR-T1", "tok-1")

    results = _race(8, tap)
    assert [r for r in results if r[1]] == [(PC, True)] and len(results) == 8
    assert st.peek_confirmation("THR-T1") is None


def test_concurrent_connections_take_a_typed_confirmation_exactly_once(st, db_path):
    new_thread(st, stage="OFFERED")
    st.arm_confirmation("THR-T1", PC)

    def say_yes():
        with db.connection(db_path) as c:
            return make_store(c).take_confirmation("THR-T1")

    assert [r for r in _race(8, say_yes) if r is not None] == [PC]


def test_transcript_is_the_seeded_rows_then_live_rows(st):
    seeded = st.transcript("THR005")
    assert len(seeded) == 2
    st.append(msg("THR005", "M-OPS", "OPERATIONS", "Calling you in 5 minutes.", minutes=600))
    got = st.transcript("THR005")
    assert got[:2] == seeded and got[2]["from"] == "operations" and got[2]["text"] == "Calling you in 5 minutes."


def test_create_writes_the_header_and_save_updates_it(st, conn):
    s = new_thread(st, stage="NEW")
    h = conn.execute("SELECT driver_id, shipment_id, thread_status FROM chat_threads "
                     "WHERE thread_id='THR-T1'").fetchone()
    assert tuple(h) == ("DRV006", "SHP1006", "OPEN")
    s.stage = "OFFERED"
    st.save(s)
    assert conn.execute("SELECT thread_status FROM chat_threads WHERE thread_id='THR-T1'").fetchone()[0] == \
        "WAITING_FOR_DRIVER"
