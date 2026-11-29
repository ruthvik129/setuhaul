"""Stampede simulation (R1): N trucks race for the same slots on a COPY of the live database.

    work DB --backup--> sim DB (meta sim=1) + N synthetic SIM drivers/shipments
        main thread: pick each racer's top option, emit sim.race_start {targets}
        N racer threads (own connection each) --Barrier--> book_slot(top option)
              BOOKED          -> WON (first try) / REBOOKED (after SLOT_TAKEN)
              SLOT_TAKEN      -> book alternatives[0] returned by the engine (max 3 attempts)
              BUSY            -> retry the same slot (not a loss)
              nothing left    -> engine.escalate on the sim DB
        join all -> integrity_report -> sim.summary

Real SQLite writers, real threads: the unique index and BEGIN IMMEDIATE decide the winner, not this module.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from datetime import timedelta
from typing import Any

from . import clock, db, engine
from .db import row

MAX_ATTEMPTS = 3
MAX_BUSY_RETRIES = 40
LATEST_FINISH_MIX = ("12:30", "13:30", None)

_lock = threading.Lock()
_state: dict[str, Any] = {"running": False, "sim_id": None, "targets": None, "summary": None, "facility_id": None}
_thread: threading.Thread | None = None


class SimBusy(Exception):
    pass


def state() -> dict[str, Any]:
    with _lock:
        out = {k: v for k, v in _state.items() if v is not None and k != "facility_id"}
        out["running"] = bool(_state["running"])
        return out


def exists() -> bool:
    return db.sim_db_path().exists() and _state["sim_id"] is not None


def _insert_racers(conn, n: int, facility_id: str) -> list[dict[str, Any]]:
    base = row(conn, "SELECT s.carrier_id, s.vehicle_id FROM shipments s JOIN vehicles v ON v.vehicle_id=s.vehicle_id "
                     "WHERE v.capacity_kg >= 14000 AND v.refrigeration_capable=0 "
                     "ORDER BY s.shipment_id LIMIT 1")
    now = clock.now()
    ts = clock.iso(now)
    racers = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        for i in range(1, n + 1):
            sid = f"SIM-{i:02d}"
            eta = clock.at_time(now, 10, 50) + timedelta(minutes=(i * 8) % 9)
            lf = LATEST_FINISH_MIX[i % len(LATEST_FINISH_MIX)]
            conn.execute("INSERT INTO drivers(driver_id, carrier_id, driver_name, phone, licence_number, "
                         "home_base_city, driver_status) VALUES (?,?,?,?,?,?, 'ACTIVE')",
                         (sid, base["carrier_id"], f"Sim driver {i:02d}", f"+91-90009{i:05d}", f"SIM-LIC-{i:04d}",
                          "Simulated"))
            conn.execute(
                "INSERT INTO shipments(shipment_id, order_reference, carrier_id, driver_id, vehicle_id, origin_name, "
                "origin_city, destination_facility_id, customer_name, product_category, load_weight_kg, pallet_count, "
                "required_dock_type, temperature_control_required, priority_code, planned_departure_ts, "
                "original_eta_ts, latest_eta_ts, expected_unload_min, current_status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"SIM-SHP-{i:02d}", f"SIM-ORD-{i:04d}", base["carrier_id"], sid, base["vehicle_id"], "Simulated yard",
                 "Simulated", facility_id, "Simulation", "FMCG", 7000 + ((i * 1000) % 8000), 10, "STANDARD", 0,
                 "NORMAL", clock.iso(now - timedelta(hours=5)), clock.iso(eta), clock.iso(eta), 60, "IN_TRANSIT",
                 ts, ts))
            racers.append({"driver_id": sid, "shipment_id": f"SIM-SHP-{i:02d}", "eta": eta, "latest_finish": lf})
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('sim','1')")
        conn.execute("DELETE FROM event_log")  # the copy starts with a clean stream: only sim events replay
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return racers


def _cons(racer: dict[str, Any]) -> engine.Constraints:
    lf = None
    if racer["latest_finish"]:
        h, m = racer["latest_finish"].split(":")
        lf = clock.at_time(racer["eta"], int(h), int(m))
    return engine.Constraints(eta=racer["eta"], confidence="HIGH", latest_finish=lf, source="ORIGINAL_PLAN")


def _plain(options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [o for o in options if not o.get("needs_approval")]


def _race(sim_path, sim_id: str, facility_id: str, racers: list[dict[str, Any]], outcomes: list[dict[str, Any]],
          out_lock: threading.Lock, barrier: threading.Barrier) -> None:
    def racer_fn(racer: dict[str, Any]) -> None:
        conn = db.connect(sim_path)
        outcome = {"racer": racer["driver_id"], "outcome": "ESCALATED", "slot_id": None, "attempts": 0}
        try:
            cons = _cons(racer)
            slot_id = racer.get("first_slot")
            try:
                barrier.wait(timeout=60)
            except threading.BrokenBarrierError:
                pass
            attempts = 0
            while slot_id and attempts < MAX_ATTEMPTS:
                attempts += 1
                res = None
                for busy in range(MAX_BUSY_RETRIES):
                    res = engine.book_slot(conn, shipment_id=racer["shipment_id"], slot_id=slot_id, cons=cons,
                                           idem_key=f"{sim_id}:{racer['shipment_id']}:{attempts}",
                                           actor_driver_id=racer["driver_id"])
                    if res["status"] != "BUSY":
                        break
                    time.sleep(0.02 + 0.01 * (busy % 5))
                assert res is not None
                if res["status"] == "BOOKED":
                    outcome.update(outcome="WON" if attempts == 1 else "REBOOKED", slot_id=slot_id)
                    break
                alts = _plain(res.get("alternatives") or [])
                slot_id = alts[0]["slot_id"] if alts else None
            outcome["attempts"] = attempts
            if outcome["outcome"] == "ESCALATED":
                engine.escalate(conn, reason_code="NO_FEASIBLE_SLOT", shipment_id=racer["shipment_id"],
                                driver_id=racer["driver_id"], thread_id=None, cons=cons, search=None,
                                summary=f"{racer['shipment_id']} lost the race and no slot is left that fits.",
                                transcript=None, suggested_action=None)
        except Exception as exc:  # a racer must always report an outcome
            outcome["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            with out_lock:
                outcomes.append(outcome)
            try:
                engine.record_event(conn, "sim.outcome", facility_id,
                                    {**outcome, "text": f"{outcome['racer']} {outcome['outcome']}"
                                                        + (f" {outcome['slot_id']}" if outcome["slot_id"] else "")})
            except Exception:
                pass
            conn.close()

    threads = [threading.Thread(target=racer_fn, args=(r,), daemon=True, name=f"racer-{r['driver_id']}")
               for r in racers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)


def _run(sim_path, sim_id: str, facility_id: str, racers: list[dict[str, Any]]) -> None:
    outcomes: list[dict[str, Any]] = []
    try:
        barrier = threading.Barrier(len(racers))
        _race(sim_path, sim_id, facility_id, racers, outcomes, threading.Lock(), barrier)
        conn = db.connect(sim_path)
        try:
            integ = engine.integrity_report(conn)
            won = sum(1 for o in outcomes if o["outcome"] == "WON")
            rebooked = sum(1 for o in outcomes if o["outcome"] == "REBOOKED")
            escalated = sum(1 for o in outcomes if o["outcome"] == "ESCALATED")
            summary = {"racers": len(racers), "won": won, "bookings": won + rebooked,
                       "double_bookings": integ["double_bookings"], "alternatives": rebooked,
                       "escalations": escalated, "integrity_ok": integ["ok"]}
            engine.record_event(conn, "sim.summary", facility_id,
                                {**summary, "text": f"{summary['racers']} trucks, {summary['bookings']} booked, "
                                                    f"{summary['double_bookings']} double bookings"})
        finally:
            conn.close()
        with _lock:
            _state["summary"] = summary
    except Exception as exc:
        with _lock:
            _state["summary"] = {"racers": len(racers), "error": f"{type(exc).__name__}: {exc}"}
    finally:
        with _lock:
            _state["running"] = False


def start_stampede(work_path, n: int, facility_id: str) -> str:
    global _thread
    n = max(2, min(int(n), 60))
    with _lock:
        if _state["running"]:
            raise SimBusy("A simulation is already running.")
        _state.update(running=True, sim_id=None, targets=None, summary=None, facility_id=facility_id)
    try:
        sim_path = db.sim_db_path()
        db.copy_db(work_path, sim_path)
        conn = db.connect(sim_path)
        try:
            racers = _insert_racers(conn, n, facility_id)
            targets: dict[str, int] = {}
            for r in racers:
                found = engine.search_options(conn, r["shipment_id"], _cons(r))
                opts = _plain(found["options"])
                r["first_slot"] = opts[0]["slot_id"] if opts else None
                if r["first_slot"]:
                    targets[r["first_slot"]] = targets.get(r["first_slot"], 0) + 1
            sim_id = "SIM-" + uuid.uuid4().hex[:8].upper()
            engine.record_event(conn, "sim.race_start", facility_id,
                                {"sim_id": sim_id, "racers": n, "targets": targets,
                                 "text": f"Stampede: {n} trucks, {len(targets)} contested slot(s)"})
        finally:
            conn.close()
    except BaseException:
        with _lock:
            _state["running"] = False
        raise
    with _lock:
        _state.update(sim_id=sim_id, targets=targets)
    _thread = threading.Thread(target=_run, args=(sim_path, sim_id, facility_id, racers), daemon=True,
                               name="stampede")
    _thread.start()
    return sim_id


def wait(timeout: float = 60.0) -> None:
    t = _thread
    if t is not None:
        t.join(timeout)


def end() -> None:
    wait(30.0)
    with _lock:
        _state.update(running=False, sim_id=None, targets=None, summary=None, facility_id=None)
    path = db.sim_db_path()
    for suffix in ("", "-wal", "-shm"):
        p = type(path)(str(path) + suffix)
        if p.exists():
            try:
                os.remove(p)
            except OSError:
                pass
