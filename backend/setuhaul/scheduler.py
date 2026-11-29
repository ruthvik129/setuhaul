"""Facility scheduler: one facility, all its trucks, one proposed sequence (OR-Tools CP-SAT).

The agent and the coordinator call this as a controlled tool. It reads structured rows only (shipments,
appointments, check-ins, ETA updates, dock events, facility rules), never chat text, and it never writes a
booking by itself: a plan is pencil until a coordinator approves it, then one transaction inks it.

Model (job shop with fixed time slots)
--------------------------------------
    truck            = job            latest ETA (+ confidence buffer) or gate-in = release time
    dock slot        = machine-time   unload duration fits the slot (engine.check_slot decides)
    appointment      = promise        start later than the promise = a missed promise
    truck unloading  = fixed task     priority = weight on waiting and lateness

    jobs ─┬─ FIXED  unloading now · starts inside the freeze window · at the gate on a slot that still fits
          │         · request waiting for approval   (pre-occupies its slot, never moved)
          └─ movable (feasible current booking, broken booking, or no booking)
                │
                ├─ feasible pairs (job, slot): ONLY engine.check_slot(ignore_occupancy=True,
                │     ignore_appointment_ids=<movable bookings>) == ok, no approval needed, slot not held
                │     by a fixed / non-movable booking.  The job's own still-feasible slot is always a pair.
                │
                ├─ CP-SAT   x[j,s] ∈ {0,1}
                │     each slot ≤ 1 job · each job ≤ 1 slot · unplaced[j] = 1 − Σ_s x[j,s]
                │     minimise Σ x[j,s]·( w_wait·pw_j·wait(j,s) + w_late·pw_j·late(j,s)
                │                         + w_change·[s ≠ current feasible slot of j] )
                │            + Σ w_unplaced·pw_j·unplaced[j]          pw = 1 + priority_weight/10
                │     one worker, fixed seed, time limit (rules.yaml) → same input, same plan
                │
                └─ greedy dispatch rule (for comparison): keep every feasible booking, then by priority,
                      ready time, promise: each takes its cheapest free pair

Approval flow
-------------
    propose_schedule ──► open_plan_card (REPLAN_PROPOSAL, only when it gains ≥ scheduler_min_gain
         (read only)        or places a truck that had no usable slot; one open card per facility)
                                   │
    decide_card(approve_plan, move_ids?) ─► decide_plan_card
         ├─ older than scheduler_plan_ttl_min ─────────────► refresh card ─► REFUSED_STALE
         └─ BEGIN IMMEDIATE
              ├─ every chosen move's fingerprint (its booking + target slot holder) re-read;
              │     changed ─► ROLLBACK ─► refresh card ─► REFUSED_STALE (names the truck)
              ├─ unloading / fixed truck in the move list ─► ROLLBACK ─► REFUSED
              ├─ cancel moved bookings (MOVED_BY_COORDINATOR, is_current=0)
              ├─ per move: engine.check_slot again, INSERT CONFIRMED (SCHEDULING_TOOL)
              │     any failure / unique-index hit ─► ROLLBACK ─► REFUSED
              ├─ notify each driver, appointment.moved / appointment.booked events, resolve card
              └─ COMMIT ─► COMMITTED
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from typing import Any

from ortools.sat.python import cp_model

from . import clock, db, engine
from .db import dumps, row, rows
from .rules import weights as rules_weights

SCALE = 1000  # integer objective: cost minutes x SCALE, plus a dock tie-break below SCALE
OBJECTIVE_TEXT = ("Less waiting between a truck being ready and its dock slot, fewer missed appointments, and "
                  "fewer changes to bookings drivers were already told about. Priority loads count more "
                  "(LOW x1, NORMAL x2, HIGH x3, CRITICAL x5). A truck left without a slot costs far more than any "
                  "wait.")
DISRUPTION_KINDS = ("appointment.invalidated", "appointment.expired", "appointment.cancelled")
ETA_WINDOW = timedelta(minutes=10)
ETA_BURST = 3

_RUN_LOCKS: dict[str, threading.Lock] = {}
_RUN_LOCKS_GUARD = threading.Lock()


# --------------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------------

def _settings(override: dict[str, Any] | None = None) -> dict[str, Any]:
    w = rules_weights()
    s = dict(w.get("scheduler") or {})
    s.update(override or {})
    return {
        "w_wait": int(s.get("w_wait", 1)),
        "w_late": int(s.get("w_late", 1)),
        "w_change": int(s.get("w_change", 45)),
        "w_unplaced": int(s.get("w_unplaced", 5000)),
        "freeze_min": int(w.get("scheduler_freeze_within_min", 45)),
        "time_limit_s": float(w.get("scheduler_time_limit_s", 5)),
        "min_gain": int(w.get("scheduler_min_gain", 30)),
        "ttl_min": int(w.get("scheduler_plan_ttl_min", 15)),
        "debounce_s": int(w.get("scheduler_debounce_s", 60)),
        "priority_weight": dict(w["priority_weight"]),
    }


def _pw(cfg: dict[str, Any], priority: str) -> int:
    return 1 + int(cfg["priority_weight"].get(priority, 0)) // 10


def _mins(a: datetime, b: datetime) -> int:
    return clock.minutes(a - b)


def _t(kg: int) -> str:
    return f"{kg / 1000:g} t"


# --------------------------------------------------------------------------------------------
# Snapshot of the facility
# --------------------------------------------------------------------------------------------

def _fingerprint(conn: sqlite3.Connection, shipment_id: str, target_slot_id: str) -> str:
    """What a move depends on: the truck's current booking and who holds the target slot right now."""
    cur = row(conn, f"SELECT appointment_id, appointment_status, slot_id FROM appointments WHERE shipment_id=? "
                    f"AND is_current=1 AND appointment_status IN {engine.ACTIVE_SQL}", (shipment_id,))
    holder = row(conn, f"SELECT appointment_id FROM appointments WHERE slot_id=? "
                       f"AND appointment_status IN {engine.ACTIVE_SQL}", (target_slot_id,))
    facts = {"shipment": shipment_id,
             "appt": [cur["appointment_id"], cur["appointment_status"], cur["slot_id"]] if cur else None,
             "target": target_slot_id, "holder": holder["appointment_id"] if holder else None}
    return hashlib.sha1(dumps(facts).encode()).hexdigest()[:16]


def _usable_slot_ids(conn: sqlite3.Connection, facility_id: str, slots: list[dict[str, Any]],
                     now: datetime) -> set[str]:
    """Future slots a truck could use at all: open, dock in service, no blocking dock event."""
    ctx = engine._load_ctx(conn, facility_id)
    out: set[str] = set()
    for s in slots:
        s0, s1 = clock.parse(s["start"]), clock.parse(s["end"])
        if s0 < now or s["slot_status"] != "OPEN" or s["dock_status"] != "ACTIVE":
            continue
        evs = ctx.events.get(s["dock_id"], [])
        if any(e["event_type"] in engine.BLOCKING_EVENTS and engine._overlaps(s0, s1, *engine._event_window(e, evs))
               for e in evs):
            continue
        out.add(s["slot_id"])
    return out


def _old_slot_reason(conn: sqlite3.Connection, job: dict[str, Any]) -> str:
    """Plain words for why a truck's current booking can no longer be used."""
    cur = job["current"]
    shp = job["shp"]
    label = f"{cur['dock_code']} {cur['start_hhmm']}"
    codes = {r["code"]: r for r in job["current_reasons"]}
    if "DOCK_EVENT" in codes:
        ev = row(conn, "SELECT event_type, event_end_ts FROM dock_status_events WHERE dock_event_id=?",
                 (codes["DOCK_EVENT"].get("event_id"),))
        if ev:
            word = engine.EVENT_WORD.get(ev["event_type"], ev["event_type"].lower())
            until = f"until {clock.hhmm(ev['event_end_ts'])}" if ev["event_end_ts"] else "with no end time"
            return f"{cur['dock_code']} {word} {until}"
        return codes["DOCK_EVENT"]["text"].rstrip(".")
    if "WEIGHT_OVER_DOCK_LIMIT" in codes:
        dock = row(conn, "SELECT max_vehicle_weight_kg AS m FROM docks WHERE dock_id=?", (cur["dock_id"],))
        return f"{_t(int(shp['load_weight_kg']))} is over {cur['dock_code']}'s {_t(int(dock['m']))} limit"
    physical = [r for r in job["current_reasons"] if r["code"] not in engine.TIMING_CODES]
    if physical:
        return physical[0]["text"].rstrip(".")
    gate = (shp.get("checkin") or {}).get("gate_in_ts")
    start = clock.parse(cur["start"])
    if "SLOT_STARTED" in codes or "BEFORE_ETA" in codes:
        if gate and clock.parse(gate) > start:
            return f"arrived {clock.hhmm(gate)}, after its {label} slot"
        if gate:
            return f"at the gate since {clock.hhmm(gate)}; {label} has passed"
        if job["ready"] > start:
            return f"ready {clock.hhmm(job['ready'])}, after its {label} slot"
        return f"{label} has passed"
    if "AFTER_LATEST_FINISH" in codes:
        return f"{label} would finish after the driver's latest finish"
    return job["current_reasons"][0]["text"].rstrip(".") if job["current_reasons"] else f"{label} no longer fits"


def _snapshot(conn: sqlite3.Connection, facility_id: str, now: datetime, cfg: dict[str, Any]) -> dict[str, Any]:
    slots = rows(conn, engine._SLOT_SQL + " WHERE sl.facility_id=? ORDER BY sl.slot_start_ts, dk.dock_code",
                 (facility_id,))
    slot_by_id = {s["slot_id"]: s for s in slots}
    active = {a["slot_id"]: a for a in rows(conn, engine._APPT_SQL + " WHERE sl.facility_id=? AND "
                                            f"a.appointment_status IN {engine.ACTIVE_SQL}", (facility_id,))}
    ctx = engine._load_ctx(conn, facility_id)
    dock_rank = {d["dock_id"]: i for i, d in enumerate(sorted(ctx.docks, key=lambda d: (int(d["max_kg"]),
                                                                                       d["dock_code"])))}
    freeze = timedelta(minutes=cfg["freeze_min"])
    jobs: list[dict[str, Any]] = []
    for r in rows(conn, "SELECT shipment_id FROM shipments WHERE destination_facility_id=? "
                        "AND current_status NOT IN ('COMPLETED','CANCELLED') ORDER BY shipment_id", (facility_id,)):
        shp = engine.load_shipment(conn, r["shipment_id"])
        assert shp is not None
        cons = engine.default_constraints(conn, shp)
        cur = shp["appointment"]
        ck = shp.get("checkin") or {}
        ready = max(engine._ready_at(cons), now)
        promise_src = cur["start"] if cur else shp["original_eta_ts"]
        job: dict[str, Any] = {
            "shipment_id": shp["shipment_id"], "shp": shp, "cons": cons, "priority": shp["priority_code"],
            "pw": _pw(cfg, shp["priority_code"]), "ready": ready, "promise": clock.parse(promise_src),
            "current": cur, "current_feasible": False, "current_reasons": [], "fixed": False,
            "fixed_reason": None, "fixed_slot_id": None, "at_gate": bool(ck.get("gate_in_ts") and not ck.get("dock_in_ts")),
            "gate_in": ck.get("gate_in_ts"),
        }
        unloading = cur and (cur["status"] == "IN_PROGRESS" or (ck.get("dock_in_ts") and not ck.get("unload_end_ts")))
        if unloading:
            job.update(fixed=True, fixed_reason="unloading now — fixed", fixed_slot_id=cur["slot_id"])
        elif cur and cur["status"] == "PENDING_CONFIRMATION":
            job.update(fixed=True, fixed_reason="request waiting for coordinator approval — fixed",
                       fixed_slot_id=cur["slot_id"])
        elif cur is None and shp.get("pending_request"):
            job.update(fixed=True, fixed_reason="request waiting for coordinator approval — fixed",
                       fixed_slot_id=shp["pending_request"]["slot_id"])
        elif cur:
            chk = engine.check_slot(conn, shp, slot_by_id[cur["slot_id"]], cons, now=now)
            job["current_feasible"] = chk.ok
            job["current_reasons"] = chk.reasons
            start = clock.parse(cur["start"])
            if chk.ok and start - now < freeze:
                job.update(fixed=True, fixed_slot_id=cur["slot_id"],
                           fixed_reason=f"starts in {_mins(start, now)} min, inside the {cfg['freeze_min']}-min "
                                        f"freeze — fixed")
            elif chk.ok and job["at_gate"]:
                job.update(fixed=True, fixed_slot_id=cur["slot_id"],
                           fixed_reason=f"at the gate since {clock.hhmm(job['gate_in'])}, slot still fits — fixed")
        jobs.append(job)

    movable = [j for j in jobs if not j["fixed"]]
    movable_appt_ids = tuple(j["current"]["appointment_id"] for j in movable if j["current"])
    held = {sid for sid, a in active.items() if a["appointment_id"] not in set(movable_appt_ids)}
    future = [s for s in slots if clock.parse(s["start"]) >= now]

    for j in movable:
        j["pairs"] = {}
        j["why_not"] = {}
        own = j["current"]["slot_id"] if j["current"] and j["current_feasible"] else None
        for s in future:
            chk = engine.check_slot(conn, j["shp"], s, j["cons"], now=now, ignore_occupancy=True,
                                    ignore_appointment_ids=movable_appt_ids)
            if s["slot_id"] == own:
                j["pairs"][s["slot_id"]] = None
                continue
            if not chk.ok:
                for rsn in chk.reasons:
                    j["why_not"].setdefault(rsn["code"], [rsn["text"], 0])[1] += 1
                continue
            if chk.needs_approval:
                j["why_not"].setdefault("NEEDS_APPROVAL", [chk.approval_reason or "Needs approval.", 0])[1] += 1
                continue
            if s["slot_id"] in held:
                j["why_not"].setdefault("HELD", ["Held by a truck that can't be moved.", 0])[1] += 1
                continue
            j["pairs"][s["slot_id"]] = None
        for sid in j["pairs"]:
            s = slot_by_id[sid]
            start = clock.parse(s["start"])
            wait = max(0, _mins(start, j["ready"]))
            late = max(0, _mins(start, j["promise"]))
            change = 1 if own and sid != own else 0
            cost = cfg["w_wait"] * j["pw"] * wait + cfg["w_late"] * j["pw"] * late + cfg["w_change"] * change
            j["pairs"][sid] = {"cost": cost, "wait": wait, "late": late, "tie": dock_rank.get(s["dock_id"], 0)}
        j["own_slot"] = own
    return {"slots": slots, "slot_by_id": slot_by_id, "active": active, "jobs": jobs, "movable": movable,
            "held": held, "ctx": ctx, "usable": _usable_slot_ids(conn, facility_id, slots, now)}


# --------------------------------------------------------------------------------------------
# Three plans: current bookings, greedy dispatch rule, CP-SAT
# --------------------------------------------------------------------------------------------

def _baseline(snap: dict[str, Any]) -> dict[str, str | None]:
    return {j["shipment_id"]: j["own_slot"] for j in snap["movable"]}


def _greedy(snap: dict[str, Any]) -> dict[str, str | None]:
    plan: dict[str, str | None] = {}
    taken: set[str] = set()
    for j in snap["movable"]:
        if j["own_slot"]:
            plan[j["shipment_id"]] = j["own_slot"]
            taken.add(j["own_slot"])
    rest = sorted((j for j in snap["movable"] if not j["own_slot"]),
                  key=lambda j: (engine.PRIORITY_RANK.get(j["priority"], 9), j["ready"], j["promise"],
                                 j["shipment_id"]))
    for j in rest:
        free = [(c["cost"], c["tie"], snap["slot_by_id"][sid]["start"], sid)
                for sid, c in j["pairs"].items() if sid not in taken]
        if free:
            sid = min(free)[3]
            plan[j["shipment_id"]] = sid
            taken.add(sid)
        else:
            plan[j["shipment_id"]] = None
    return plan


def _solve(snap: dict[str, Any], cfg: dict[str, Any], hint: dict[str, str | None],
           time_limit_s: float) -> tuple[dict[str, str | None], dict[str, Any]]:
    m = cp_model.CpModel()
    x: dict[tuple[str, str], cp_model.IntVar] = {}
    by_slot: dict[str, list[cp_model.IntVar]] = {}
    terms = []
    for j in snap["movable"]:
        jid = j["shipment_id"]
        own_vars = []
        for sid, c in sorted(j["pairs"].items()):
            v = m.new_bool_var(f"x_{jid}_{sid}")
            x[(jid, sid)] = v
            own_vars.append(v)
            by_slot.setdefault(sid, []).append(v)
            terms.append((c["cost"] * SCALE + c["tie"]) * v)
            m.add_hint(v, 1 if hint.get(jid) == sid else 0)
        if own_vars:
            m.add_at_most_one(own_vars)
        penalty = cfg["w_unplaced"] * j["pw"] * SCALE
        terms.append(penalty * (1 - sum(own_vars)) if own_vars else penalty)
    for vs in by_slot.values():
        if len(vs) > 1:
            m.add_at_most_one(vs)
    m.minimize(sum(terms))
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_time_in_seconds = time_limit_s
    t0 = time.perf_counter()
    status = solver.solve(m)
    wall_ms = int(round((time.perf_counter() - t0) * 1000))
    name = {cp_model.OPTIMAL: "OPTIMAL", cp_model.FEASIBLE: "FEASIBLE"}.get(status, "NO_SOLUTION")
    plan: dict[str, str | None] = {}
    if name == "NO_SOLUTION":
        return dict(hint), {"status": name, "wall_ms": wall_ms, "objective": None,
                            "variables": len(x), "jobs": len(snap["movable"])}
    for j in snap["movable"]:
        plan[j["shipment_id"]] = next((sid for sid in j["pairs"] if solver.value(x[(j["shipment_id"], sid)])),
                                      None)
    return plan, {"status": name, "wall_ms": wall_ms, "objective": None, "variables": len(x),
                  "jobs": len(snap["movable"])}


def _metrics(snap: dict[str, Any], plan: dict[str, str | None], cfg: dict[str, Any], now: datetime) -> dict[str, Any]:
    wait_total = pw_wait = missed = changes = unplaced = 0
    objective = 0
    occupied: set[str] = set(snap["held"])
    for j in snap["jobs"]:
        if j["fixed"]:
            s = snap["slot_by_id"][j["fixed_slot_id"]]
            start = clock.parse(s["start"])
            if j["current"] and j["current"]["status"] == "IN_PROGRESS":
                continue
            w = max(0, _mins(start, j["ready"]))
            wait_total += w
            pw_wait += j["pw"] * w
            if start > j["promise"]:
                missed += 1
            continue
        sid = plan.get(j["shipment_id"])
        if j["own_slot"] and sid != j["own_slot"]:
            changes += 1
        if sid is None:
            unplaced += 1
            missed += 1
            objective += cfg["w_unplaced"] * j["pw"]
            continue
        c = j["pairs"][sid]
        occupied.add(sid)
        wait_total += c["wait"]
        pw_wait += j["pw"] * c["wait"]
        objective += c["cost"]
        if c["late"] > 0:
            missed += 1
    used = len(occupied & snap["usable"])
    open_n = len(snap["usable"])
    return {"waiting_min": wait_total, "priority_weighted_waiting": pw_wait, "missed_promises": missed,
            "changes": changes, "unplaced": unplaced, "slots_used": used, "slots_open": open_n,
            "utilisation": round(used / open_n, 3) if open_n else 0.0, "objective": objective}


# --------------------------------------------------------------------------------------------
# Readout lines
# --------------------------------------------------------------------------------------------

def _line(conn: sqlite3.Connection, snap: dict[str, Any], plan: dict[str, str | None], j: dict[str, Any],
          sid: str) -> dict[str, Any]:
    s = snap["slot_by_id"][sid]
    start = clock.parse(s["start"])
    new_label = f"{s['dock_code']} {clock.hhmm(start)}"
    cur = j["current"]
    vs_promise = _mins(start, j["promise"])
    if j["fixed"]:
        status, reason = "FIXED", j["fixed_reason"]
    elif cur and cur["slot_id"] == sid:
        status = "KEEP"
        reason = "keeps promise" if vs_promise <= 0 else "keeps the slot the driver was told"
    elif cur:
        status = "MOVE"
        if not j["current_feasible"]:
            reason = f"{_old_slot_reason(conn, j)} — moved to {new_label}"
        else:
            old_start = clock.parse(cur["start"])
            taker = next((k for k, v in plan.items() if v == cur["slot_id"]), None)
            if start < old_start:
                reason = (f"earlier: {new_label} instead of {cur['dock_code']} {cur['start_hhmm']}, "
                          f"{_mins(old_start, start)} min less waiting")
            elif taker:
                reason = f"gives {cur['dock_code']} {cur['start_hhmm']} to {taker} — moved to {new_label}"
            else:
                reason = f"moved to {new_label}"
    else:
        status = "NEW"
        kg = int(j["shp"]["load_weight_kg"])
        weight_bound = [d for d in snap["ctx"].docks
                        if any(r["code"] == "WEIGHT_OVER_DOCK_LIMIT"
                               for r in engine._dock_reasons(snap["ctx"].rules, j["shp"], d))]
        fits = [int(d["max_kg"]) for d in snap["ctx"].docks if not engine._dock_reasons(snap["ctx"].rules, j["shp"], d)]
        if weight_bound and fits:
            reason = f"{_t(kg)} needs a {_t(min(fits))} dock — {new_label}"
        else:
            reason = f"needs a slot, ready {clock.hhmm(j['ready'])} — {new_label}"
    if status in ("MOVE", "NEW") and not j["fixed"]:
        c = j["pairs"].get(sid) or {}
        if c.get("wait"):
            reason += f", waits {c['wait']} min"
    out: dict[str, Any] = {
        "move_id": j["shipment_id"], "shipment_id": j["shipment_id"], "priority": j["priority"],
        "dock_code": s["dock_code"], "slot_id": sid, "start_hhmm": clock.hhmm(s["start"]),
        "end_hhmm": clock.hhmm(s["end"]), "status": status, "ready_hhmm": clock.hhmm(j["ready"]),
        "waiting_min": 0 if (cur and cur["status"] == "IN_PROGRESS") else max(0, _mins(start, j["ready"])),
        "minutes_vs_promise": vs_promise, "reason": reason,
        "fingerprint": None if j["fixed"] else _fingerprint(conn, j["shipment_id"], sid),
    }
    if status == "MOVE" and cur:
        out.update(from_slot_id=cur["slot_id"], from_dock_code=cur["dock_code"], from_hhmm=cur["start_hhmm"],
                   from_appointment_id=cur["appointment_id"])
    return out


def _unplaced_reasons(j: dict[str, Any]) -> list[str]:
    order = sorted(j["why_not"].items(), key=lambda kv: (kv[0] in engine.TIMING_CODES or kv[0] == "HELD",
                                                         -kv[1][1]))
    out = [f"{text.rstrip('.')} ({n} slots)" if n > 1 else text.rstrip(".") for _, (text, n) in order[:4]]
    if not out:
        out = ["No dock slot is left today."]
    if j["current"] and not j["current_feasible"]:
        out.insert(0, f"Current booking {j['current']['dock_code']} {j['current']['start_hhmm']} can't be used")
    return out


# --------------------------------------------------------------------------------------------
# Public: propose (read only)
# --------------------------------------------------------------------------------------------

def propose_schedule(conn: sqlite3.Connection, facility_id: str, *, now: datetime | None = None,
                     freeze_within_min: int | None = None, time_limit_s: float | None = None,
                     weights: dict[str, Any] | None = None) -> dict[str, Any]:
    now = now or clock.now()
    cfg = _settings(weights)
    if freeze_within_min is not None:
        cfg["freeze_min"] = int(freeze_within_min)
    snap = _snapshot(conn, facility_id, now, cfg)
    baseline = _baseline(snap)
    greedy = _greedy(snap)
    plan, solver = _solve(snap, cfg, greedy, time_limit_s if time_limit_s is not None else cfg["time_limit_s"])

    m_base = _metrics(snap, baseline, cfg, now)
    m_greedy = _metrics(snap, greedy, cfg, now)
    m_plan = _metrics(snap, plan, cfg, now)
    flags: list[dict[str, Any]] = []
    used_greedy = False
    if m_plan["objective"] > m_greedy["objective"]:
        # Only possible when the solver stopped at its time limit; never hide it.
        plan, m_plan, used_greedy = greedy, m_greedy, True
        flags.append({"text": f"The solver stopped at its {cfg['time_limit_s']:g} s limit with a worse plan than "
                              f"the dispatch rule, so the dispatch-rule plan is proposed.", "warn": True})
    solver["objective"] = m_plan["objective"]
    gain_vs_greedy = m_greedy["objective"] - m_plan["objective"]
    if used_greedy:
        comparison = "Proposed plan is the dispatch-rule plan (solver time limit)."
    elif gain_vs_greedy > 0:
        extra = [sid for sid, v in plan.items() if v and greedy.get(sid) is None]
        placed = f" It places {', '.join(sorted(extra))}, which the dispatch rule leaves without a slot." if extra else ""
        comparison = (f"CP-SAT beat the dispatch rule by {gain_vs_greedy} cost points: unplaced "
                      f"{m_greedy['unplaced']} → {m_plan['unplaced']}, priority-weighted waiting "
                      f"{m_greedy['priority_weighted_waiting']} → {m_plan['priority_weighted_waiting']} min, "
                      f"changes {m_greedy['changes']} → {m_plan['changes']}.{placed}")
    else:
        comparison = ("CP-SAT found the same cost as the dispatch rule on this data"
                      + (" and proved no better plan exists." if solver["status"] == "OPTIMAL" else "."))
    flags.append({"text": comparison})

    sequence: list[dict[str, Any]] = []
    for j in snap["jobs"]:
        sid = j["fixed_slot_id"] if j["fixed"] else plan.get(j["shipment_id"])
        if sid is not None:
            sequence.append(_line(conn, snap, plan, j, sid))
    sequence.sort(key=lambda ln: (snap["slot_by_id"][ln["slot_id"]]["start"], ln["dock_code"]))
    unplaced = [{"shipment_id": j["shipment_id"], "priority": j["priority"], "reasons": _unplaced_reasons(j)}
                for j in snap["movable"] if plan.get(j["shipment_id"]) is None]
    by_id = {j["shipment_id"]: j for j in snap["jobs"]}
    call_to_dock = [{"shipment_id": ln["shipment_id"], "dock_code": ln["dock_code"], "start_hhmm": ln["start_hhmm"],
                     "reason": f"At the gate since {clock.hhmm(by_id[ln['shipment_id']]['gate_in'])}; "
                               f"call to {ln['dock_code']} for {ln['start_hhmm']}"}
                    for ln in sequence if by_id[ln["shipment_id"]]["at_gate"]]

    moves = [ln for ln in sequence if ln["status"] in ("MOVE", "NEW")]
    gain = m_base["objective"] - m_plan["objective"]
    newly_placed = m_base["unplaced"] - m_plan["unplaced"]
    worthwhile = bool(moves) and (gain >= cfg["min_gain"] or newly_placed > 0)
    plan_id = "PLAN-" + hashlib.sha1(dumps({"f": facility_id, "as_of": clock.iso(now),
                                            "m": [(x["shipment_id"], x["slot_id"]) for x in moves]}
                                           ).encode()).hexdigest()[:10].upper()
    return {
        "plan_id": plan_id, "facility_id": facility_id, "as_of": clock.iso(now), "as_of_hhmm": clock.hhmm(now),
        "solver": solver, "objective_text": OBJECTIVE_TEXT,
        "weights": {k: cfg[k] for k in ("w_wait", "w_late", "w_change", "w_unplaced")},
        "freeze_within_min": cfg["freeze_min"],
        "baseline": m_base, "greedy": m_greedy, "plan": m_plan,
        "comparison": comparison, "used_greedy": used_greedy, "flags": flags,
        "gain": gain, "newly_placed": newly_placed, "worthwhile": worthwhile,
        "sequence": sequence, "moves": moves, "unplaced": unplaced, "call_to_dock": call_to_dock,
    }


def plan_hint(conn: sqlite3.Connection, shipment_id: str, *, now: datetime | None = None) -> dict[str, Any] | None:
    """Read-only: what the facility-wide plan would give this one truck (for the agent as a controlled tool)."""
    shp = engine.load_shipment(conn, shipment_id)
    if shp is None or shp["current_status"] in engine.CLOSED_SHIPMENT:
        return None
    plan = propose_schedule(conn, shp["destination_facility_id"], now=now)
    line = next((ln for ln in plan["sequence"] if ln["shipment_id"] == shipment_id), None)
    if line:
        return {"as_of": plan["as_of"], "placed": True, **line}
    miss = next((u for u in plan["unplaced"] if u["shipment_id"] == shipment_id), None)
    return {"as_of": plan["as_of"], "placed": False, "shipment_id": shipment_id,
            "reasons": miss["reasons"] if miss else []}


# --------------------------------------------------------------------------------------------
# Card: open / refresh, latest plan
# --------------------------------------------------------------------------------------------

def _meta_get(conn: sqlite3.Connection, key: str) -> Any:
    r = row(conn, "SELECT value FROM meta WHERE key=?", (key,))
    return json.loads(r["value"]) if r else None


def _meta_put(conn: sqlite3.Connection, key: str, value: Any) -> None:
    with engine._txn(conn):
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", (key, dumps(value)))


def latest_plan(conn: sqlite3.Connection, facility_id: str) -> dict[str, Any] | None:
    return _meta_get(conn, f"scheduler.latest.{facility_id}")


def _pct(v: float) -> str:
    return f"{round(v * 100)}%"


def _card_payload(plan: dict[str, Any], reason: str) -> dict[str, Any]:
    b, p = plan["baseline"], plan["plan"]
    facts = (f"{plan['objective_text']} Before → after: waiting {b['waiting_min']} → {p['waiting_min']} min, "
             f"missed promises {b['missed_promises']} → {p['missed_promises']}, changes {b['changes']} → "
             f"{p['changes']}, unplaced {b['unplaced']} → {p['unplaced']}, utilisation {_pct(b['utilisation'])} → "
             f"{_pct(p['utilisation'])}. Prepared {plan['as_of_hhmm']} ({reason}).")
    flags = [dict(f) for f in plan["flags"]]
    for u in plan["unplaced"]:
        flags.append({"text": f"{u['shipment_id']} still has no slot: {u['reasons'][0]}", "warn": True})
    focus = sorted({m["slot_id"] for m in plan["moves"]} | {m["from_slot_id"] for m in plan["moves"]
                                                           if m.get("from_slot_id")})
    has_moves = bool(plan["moves"])
    actions = ([{"id": "discard", "label": "Discard", "primary": False},
                {"id": "approve_plan", "label": "Approve plan", "primary": True}] if has_moves
               else [{"id": "discard", "label": "Close", "primary": True}])
    return {"facts": facts, "flags": flags, "actions": actions, "focus_slot_ids": focus,
            "plan_id": plan["plan_id"], "as_of": plan["as_of"], "as_of_hhmm": plan["as_of_hhmm"],
            "moves": plan["moves"], "unplaced": plan["unplaced"], "call_to_dock": plan["call_to_dock"],
            "metrics": {"baseline": b, "greedy": plan["greedy"], "plan": p}, "solver": plan["solver"],
            "comparison": plan["comparison"], "objective_text": plan["objective_text"], "trigger": reason}


def _title(conn: sqlite3.Connection, plan: dict[str, Any]) -> str:
    f = row(conn, "SELECT facility_name FROM facilities WHERE facility_id=?", (plan["facility_id"],))
    n = len(plan["moves"])
    return (f"Re-plan {f['facility_name'] if f else plan['facility_id']}: {n} change{'s' if n != 1 else ''}, "
            f"waiting {plan['baseline']['waiting_min']} → {plan['plan']['waiting_min']} min")


def _open_card_row(conn: sqlite3.Connection, facility_id: str) -> dict[str, Any] | None:
    return row(conn, "SELECT * FROM coordinator_cards WHERE facility_id=? AND kind='REPLAN_PROPOSAL' "
                     "AND status='OPEN' ORDER BY created_at DESC LIMIT 1", (facility_id,))


def _refresh_card(conn: sqlite3.Connection, card_row: dict[str, Any], plan: dict[str, Any], reason: str,
                  extra: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = _card_payload(plan, reason)
    payload.update(extra or {})
    with engine._txn(conn):
        engine._update_card_payload(conn, card_row["card_id"], payload)
        conn.execute("UPDATE coordinator_cards SET title=? WHERE card_id=?", (_title(conn, plan), card_row["card_id"]))
        engine.record_event(conn, "card.updated", card_row["facility_id"],
                            {"card_id": card_row["card_id"], "kind": "REPLAN_PROPOSAL",
                             "text": f"{card_row['slip_no']} re-plan refreshed ({reason})"})
    card = engine._get_card(conn, card_row["card_id"])
    assert card is not None
    return card


def open_plan_card(conn: sqlite3.Connection, facility_id: str, plan: dict[str, Any], *,
                   reason: str) -> dict[str, Any] | None:
    """Open or refresh the facility's one REPLAN_PROPOSAL card when the plan is worth a decision."""
    existing = _open_card_row(conn, facility_id)
    if not plan["worthwhile"]:
        if existing:
            with engine._txn(conn):
                engine._resolve_card(conn, engine._card_view(existing),
                                     "Superseded: the current schedule is already the best found")
        return None
    if existing:
        return _refresh_card(conn, existing, plan, reason)
    priority = "HIGH" if plan["newly_placed"] > 0 else "NORMAL"
    return engine.open_card(conn, kind="REPLAN_PROPOSAL", priority=priority, facility_id=facility_id,
                            shipment_id=None, title=_title(conn, plan), payload=_card_payload(plan, reason))


def _no_gain_note(plan: dict[str, Any]) -> str:
    p = plan["plan"]
    return (f"Current schedule is already the best found: waiting {p['waiting_min']} min, missed promises "
            f"{p['missed_promises']}, unplaced {p['unplaced']}, utilisation {_pct(p['utilisation'])}. "
            f"{plan['comparison']}")


def _run_lock(facility_id: str) -> threading.Lock:
    with _RUN_LOCKS_GUARD:
        return _RUN_LOCKS.setdefault(facility_id, threading.Lock())


def propose_and_publish(conn: sqlite3.Connection, facility_id: str, *, reason: str,
                        now: datetime | None = None) -> dict[str, Any]:
    """Run the scheduler, remember the plan, open/refresh the card when worthwhile. Never books.
    One run per facility at a time: an on-demand run waits for a ticker run to finish."""
    with _run_lock(facility_id):
        return _publish(conn, facility_id, reason=reason, now=now)


def _publish(conn: sqlite3.Connection, facility_id: str, *, reason: str, now: datetime | None) -> dict[str, Any]:
    plan = propose_schedule(conn, facility_id, now=now)
    _meta_put(conn, f"scheduler.latest.{facility_id}", plan)
    card = open_plan_card(conn, facility_id, plan, reason=reason)
    return {**plan, "card": card, "note": None if card else _no_gain_note(plan)}


# --------------------------------------------------------------------------------------------
# Approval (engine.decide_card dispatches REPLAN_PROPOSAL here)
# --------------------------------------------------------------------------------------------

def _stale(conn: sqlite3.Connection, card: dict[str, Any], reason: str, now: datetime) -> dict[str, Any]:
    plan = propose_schedule(conn, card["facility_id"], now=now)
    _meta_put(conn, f"scheduler.latest.{card['facility_id']}", plan)
    existing = row(conn, "SELECT * FROM coordinator_cards WHERE card_id=?", (card["card_id"],))
    assert existing is not None
    fresh = _refresh_card(conn, existing, plan, "refreshed after a refused approval",
                          {"last_refusal": reason,
                           "flags": [{"text": reason, "warn": True}] + _card_payload(plan, "")["flags"]})
    return {"status": "REFUSED_STALE", "reason": reason, "card": fresh}


def _what_changed(conn: sqlite3.Connection, move: dict[str, Any]) -> str:
    sid = move["shipment_id"]
    cur = row(conn, engine._APPT_SQL + f" WHERE a.shipment_id=? AND a.is_current=1 "
                                       f"AND a.appointment_status IN {engine.ACTIVE_SQL}", (sid,))
    if move.get("from_appointment_id") and (cur is None or cur["appointment_id"] != move["from_appointment_id"]):
        return (f"{sid}'s booking changed (now {cur['dock_code']} {clock.hhmm(cur['start'])})" if cur
                else f"{sid}'s booking was cancelled")
    if cur and cur["status"] == "IN_PROGRESS":
        return f"{sid} started unloading"
    holder = row(conn, f"SELECT a.shipment_id FROM appointments a WHERE a.slot_id=? "
                       f"AND a.appointment_status IN {engine.ACTIVE_SQL}", (move["slot_id"],))
    target = f"{move['dock_code']} {move['start_hhmm']}"
    if holder:
        return f"{target}, planned for {sid}, is now held by {holder['shipment_id']}"
    return f"{target}, planned for {sid}, changed since the plan was prepared"


def decide_plan_card(conn: sqlite3.Connection, card: dict[str, Any], *, action: str, coordinator_id: str,
                     move_ids: list[str] | None = None, now: datetime | None = None) -> dict[str, Any]:
    now = now or clock.now()
    if action == "discard":
        with engine._txn(conn):
            engine._resolve_card(conn, card, f"{coordinator_id} discarded the re-plan")
        return {"status": "COMMITTED", "card": engine._get_card(conn, card["card_id"])}
    if action != "approve_plan":
        return {"status": "REFUSED", "reason": f"'{action}' is not an action for this card.", "card": card}

    payload = card["payload"]
    moves = payload.get("moves") or []
    chosen = moves if move_ids is None else [m for m in moves if m["move_id"] in set(move_ids)]
    if move_ids is not None and len(chosen) != len(set(move_ids)):
        return {"status": "REFUSED", "reason": "Not committed: some chosen lines are not on this plan.", "card": card}
    if not chosen:
        return {"status": "REFUSED", "reason": "Pick at least one change to approve.", "card": card}
    cfg = _settings()
    age = now - clock.parse(payload["as_of"])
    if age > timedelta(minutes=cfg["ttl_min"]):
        return _stale(conn, card, f"Not committed: this plan was prepared at {payload['as_of_hhmm']}, more than "
                                  f"{cfg['ttl_min']} min ago. Review the refreshed plan.", now)

    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if engine._is_busy(exc):
            return {"status": "REFUSED", "reason": "Not committed: the booking system is busy. Try again.",
                    "card": card}
        raise
    stale_reason: str | None = None
    try:
        stale = [m for m in chosen if _fingerprint(conn, m["shipment_id"], m["slot_id"]) != m["fingerprint"]]
        if stale:
            stale_reason = "Not committed: " + "; ".join(_what_changed(conn, m) for m in stale) + "."
            engine._rollback(conn)
        else:
            # Fixed trucks never move: re-assert against the live rows inside the transaction.
            for m in chosen:
                shp = engine.load_shipment(conn, m["shipment_id"])
                assert shp is not None
                cur, ck = shp["appointment"], shp.get("checkin") or {}
                if (cur and cur["status"] in ("IN_PROGRESS", "PENDING_CONFIRMATION")) or \
                        (ck.get("dock_in_ts") and not ck.get("unload_end_ts")):
                    engine._rollback(conn)
                    return {"status": "REFUSED", "reason": f"Not committed: {m['shipment_id']} is fixed "
                                                           f"(unloading or waiting for approval) and can't be moved.",
                            "card": card}
            unchosen_by_appt = {m.get("from_appointment_id"): m["shipment_id"] for m in moves
                                if m not in chosen and m.get("from_appointment_id")}
            released: list[str] = []
            for m in chosen:
                if m.get("from_appointment_id"):
                    engine._cancel_row(conn, m["from_appointment_id"], "MOVED_BY_COORDINATOR", now)
                    released.append(m["from_appointment_id"])
            made: list[dict[str, Any]] = []
            for m in chosen:
                shp = engine.load_shipment(conn, m["shipment_id"])
                assert shp is not None
                chk = engine.check_slot(conn, shp, m["slot_id"], engine.default_constraints(conn, shp), now=now)
                if not chk.ok or chk.needs_approval:
                    engine._rollback(conn)
                    target = f"{m['dock_code']} {m['start_hhmm']}"
                    occ = next((r for r in chk.reasons if r["code"] == "OCCUPIED"), None)
                    holder_appt = row(conn, f"SELECT appointment_id FROM appointments WHERE slot_id=? AND "
                                            f"appointment_status IN {engine.ACTIVE_SQL}", (m["slot_id"],))
                    if occ and holder_appt and holder_appt["appointment_id"] in unchosen_by_appt:
                        why = (f"{target} is still held by {occ['holder_shipment_id']}; approve "
                               f"{unchosen_by_appt[holder_appt['appointment_id']]}'s change too")
                    else:
                        why = (chk.reasons[0]["text"].rstrip(".") if chk.reasons
                               else chk.approval_reason or "needs approval")
                    return {"status": "REFUSED", "reason": f"Not committed: {m['shipment_id']} on {target}: {why}.",
                            "card": card}
                appt_id = engine._insert_appt(conn, shipment_id=m["shipment_id"], slot_id=m["slot_id"],
                                              status="CONFIRMED", source="SCHEDULING_TOOL", is_current=1,
                                              replaced=m.get("from_appointment_id"), now=now,
                                              confirmation_ref=coordinator_id)
                made.append({"shipment_id": m["shipment_id"], "appointment_id": appt_id, "slot_id": m["slot_id"],
                             "replaced_appointment_id": m.get("from_appointment_id")})
                fac = row(conn, "SELECT facility_name FROM facilities WHERE facility_id=?", (card["facility_id"],))
                fac_name = fac["facility_name"] if fac else "facility"
                slot_text = f"{m['dock_code']} at {m['start_hhmm']}–{m['end_hhmm']}"
                if m["status"] == "MOVE":
                    engine.notify_driver(conn, m["shipment_id"],
                                         f"The {fac_name} coordinator moved your booking from {m['from_dock_code']} "
                                         f"{m['from_hhmm']} to {slot_text}. Your new slot is confirmed.")
                    engine.record_event(conn, "appointment.moved", card["facility_id"],
                                        {"appointment_id": appt_id, "shipment_id": m["shipment_id"],
                                         "driver_id": shp["driver_id"], "slot_id": m["slot_id"],
                                         "dock_code": m["dock_code"], "start_hhmm": m["start_hhmm"],
                                         "replaced_appointment_id": m.get("from_appointment_id"),
                                         "source": "SCHEDULING_TOOL",
                                         "text": f"{m['shipment_id']} moved {m['from_dock_code']} {m['from_hhmm']} → "
                                                 f"{m['dock_code']} {m['start_hhmm']} (approved re-plan)"})
                else:
                    engine.notify_driver(conn, m["shipment_id"],
                                         f"The {fac_name} coordinator booked you on {slot_text}. "
                                         f"Your slot is confirmed.")
                    engine.record_event(conn, "appointment.booked", card["facility_id"],
                                        {"appointment_id": appt_id, "shipment_id": m["shipment_id"],
                                         "driver_id": shp["driver_id"], "slot_id": m["slot_id"],
                                         "dock_code": m["dock_code"], "start_hhmm": m["start_hhmm"],
                                         "source": "SCHEDULING_TOOL",
                                         "text": f"{m['shipment_id']} booked {m['dock_code']} {m['start_hhmm']} "
                                                 f"(approved re-plan)"})
            for appt_id in released:
                for r in rows(conn, "SELECT * FROM coordinator_cards WHERE appointment_id=? AND status='OPEN' "
                                    "AND kind='BOOKING_INVALIDATED'", (appt_id,)):
                    engine._resolve_card(conn, engine._card_view(r), "Rebooked by the approved re-plan")
            resolution = f"{coordinator_id} approved {len(chosen)} of {len(moves)} re-plan changes"
            engine._resolve_card(conn, card, resolution)
            conn.execute("COMMIT")
            return {"status": "COMMITTED", "reason": resolution, "appointments": made,
                    "card": engine._get_card(conn, card["card_id"])}
    except sqlite3.IntegrityError as exc:
        engine._rollback(conn)
        return {"status": "REFUSED", "reason": f"Not committed: another booking landed on a planned slot ({exc}).",
                "card": card}
    except BaseException:
        engine._rollback(conn)
        raise
    assert stale_reason is not None
    return _stale(conn, card, stale_reason, now)


# --------------------------------------------------------------------------------------------
# Disruption trigger (server ticker)
# --------------------------------------------------------------------------------------------

def _max(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> int:
    r = row(conn, sql, params)
    return int(r["m"] or 0) if r else 0


def ticker_step(conn: sqlite3.Connection, facility_id: str, *, now: datetime | None = None) -> dict[str, Any] | None:
    """Mark the facility dirty on disruptions; propose once nothing new happened for scheduler_debounce_s."""
    now = now or clock.now()
    cfg = _settings()
    key = f"scheduler.watch.{facility_id}"
    st = _meta_get(conn, key)
    ev_max = _max(conn, "SELECT MAX(event_id) AS m FROM event_log")
    dock_max = _max(conn, "SELECT MAX(rowid) AS m FROM dock_status_events")
    eta_max = _max(conn, "SELECT MAX(rowid) AS m FROM eta_updates")
    if st is None:
        _meta_put(conn, key, {"event_id": ev_max, "dock_rowid": dock_max, "eta_rowid": eta_max, "eta_times": [],
                              "dirty_since": None})
        return None
    disruptions = rows(conn, "SELECT kind FROM event_log WHERE event_id > ? AND facility_id=? AND kind IN "
                             "(" + ",".join("?" * len(DISRUPTION_KINDS)) + ")",
                       (st["event_id"], facility_id, *DISRUPTION_KINDS))
    eta_events = _max(conn, "SELECT COUNT(*) AS m FROM event_log WHERE event_id > ? AND facility_id=? "
                            "AND kind='eta.updated'", (st["event_id"], facility_id))
    eta_rows = _max(conn, "SELECT COUNT(*) AS m FROM eta_updates e JOIN shipments s ON s.shipment_id = e.shipment_id "
                          "WHERE e.rowid > ? AND s.destination_facility_id=?", (st["eta_rowid"], facility_id))
    new_dock = _max(conn, "SELECT COUNT(*) AS m FROM dock_status_events e JOIN docks d ON d.dock_id = e.dock_id "
                          "WHERE e.rowid > ? AND d.facility_id=?", (st["dock_rowid"], facility_id))
    eta_times = [t for t in st.get("eta_times", []) if now - clock.parse(t) < ETA_WINDOW]
    eta_times += [clock.iso(now)] * max(eta_events, eta_rows)
    disrupted = bool(disruptions or new_dock)
    if len(eta_times) >= ETA_BURST:
        disrupted, eta_times = True, []
    st.update(event_id=ev_max, dock_rowid=dock_max, eta_rowid=eta_max, eta_times=eta_times)
    if disrupted:
        st["dirty_since"] = clock.iso(now)
    result = None
    if st.get("dirty_since") and (now - clock.parse(st["dirty_since"])).total_seconds() >= cfg["debounce_s"]:
        lock = _run_lock(facility_id)
        if lock.acquire(blocking=False):  # a run is already going: stay dirty, try next tick
            try:
                result = _publish(conn, facility_id, reason="after a disruption", now=now)
                st["dirty_since"] = None
                # Our own card events are not disruptions; skip past them.
                st["event_id"] = _max(conn, "SELECT MAX(event_id) AS m FROM event_log")
            finally:
                lock.release()
    _meta_put(conn, key, st)
    return result
