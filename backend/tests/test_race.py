"""R3 race proof: N separate processes, each with its own SQLite connection, book one free slot.

Every rep starts from a fresh copy of a template DB that holds N synthetic shipments. Workers
are long-lived spawn-context processes; per rep they open a connection (WAL, busy_timeout 5000),
report ready (a barrier over pipes), spin until a shared wall-clock start instant, then call
engine.book_slot for the same slot. A BUSY result is counted separately and retried: it is not a loss. Each rep must end
with exactly one BOOKED, every other racer SLOT_TAKEN, and a clean integrity report.

    INTEGRITY_REPS=5 .venv/bin/python -m pytest -q -k integrity      # quick
    .venv/bin/python -m pytest -q -k integrity -s                    # full 200 reps per N
"""

from __future__ import annotations

import multiprocessing as mp
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from setuhaul import db, engine

REPS = int(os.environ.get("INTEGRITY_REPS", "200"))
TARGET_SLOT = "SLOT-JAI-006"  # D1 13:00, free in the seed
NOW = "2026-08-04T10:42:00+05:30"
MAX_BUSY_RETRIES = 50
RESULTS: list[dict[str, Any]] = []


def sim_id(i: int) -> str:
    return f"SIM-{i + 1:02d}"


def build_template(path: Path, n: int) -> None:
    db.fresh_from_seed(path)
    with db.connection(path) as conn:
        base = db.row(conn, "SELECT carrier_id, vehicle_id FROM shipments WHERE shipment_id='SHP1012'")
        assert base is not None
        conn.execute("BEGIN IMMEDIATE")
        for i in range(n):
            sid = sim_id(i)
            conn.execute("INSERT INTO drivers(driver_id, carrier_id, driver_name, phone, licence_number, driver_status) "
                         "VALUES (?,?,?,?,?, 'ACTIVE')",
                         (f"DRV-{sid}", base["carrier_id"], f"Racer {i + 1}", f"+91-95000{i:05d}", f"LIC-{sid}"))
            conn.execute(
                "INSERT INTO shipments(shipment_id, order_reference, carrier_id, driver_id, vehicle_id, origin_name, "
                "origin_city, destination_facility_id, customer_name, product_category, load_weight_kg, pallet_count, "
                "required_dock_type, temperature_control_required, priority_code, planned_departure_ts, "
                "original_eta_ts, expected_unload_min, current_status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,'Race origin','Ajmer','FAC-JAI-01','Race customer','General cargo',8000,10,"
                "'STANDARD',0,'NORMAL','2026-08-04T06:00:00+05:30','2026-08-04T10:50:00+05:30',45,'IN_TRANSIT',"
                "'2026-08-04T06:00:00+05:30','2026-08-04T06:00:00+05:30')",
                (sid, f"ORD-RACE-{sid}", base["carrier_id"], f"DRV-{sid}", base["vehicle_id"]))
        conn.execute("COMMIT")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def worker(index: int, pipe: Any) -> None:
    """Runs in its own process. Per rep: job -> connect -> "ready" -> "go" at a shared instant -> book."""
    from setuhaul import clock
    clock.set_now(NOW, frozen=True)
    sid = sim_id(index)
    while True:
        job = pipe.recv()
        if job is None:
            return
        db_path, skip = job
        conn = db.connect(db_path)
        cons = engine.Constraints(eta=clock.parse("2026-08-04T10:50:00+05:30"))
        conn.execute("SELECT 1").fetchone()
        pipe.send("ready")
        start_at = pipe.recv()  # barrier: sent only after every racer is ready
        while time.time() < start_at:
            pass
        started = time.time()
        busy = 0
        status = "BUSY"
        while busy <= MAX_BUSY_RETRIES:
            res = engine.book_slot(conn, shipment_id=sid, slot_id=TARGET_SLOT, cons=cons,
                                   actor_driver_id=f"DRV-{sid}", skip_feasibility=skip)
            status = res["status"]
            if status != "BUSY":
                break
            busy += 1
        conn.close()
        pipe.send({"index": index, "status": status, "busy": busy, "started": started})


@dataclass
class Pool:
    """N long-lived spawn-context processes. Pipes only: no named semaphores (sandbox friendly)."""
    n: int
    ctx: Any
    procs: list[Any] = field(default_factory=list)
    pipes: list[Any] = field(default_factory=list)

    def start(self) -> None:
        for i in range(self.n):
            parent_end, child_end = self.ctx.Pipe()
            p = self.ctx.Process(target=worker, args=(i, child_end), daemon=True)
            p.start()
            child_end.close()
            self.procs.append(p)
            self.pipes.append(parent_end)

    def _recv(self, pipe: Any) -> Any:
        if not pipe.poll(120):
            raise TimeoutError("race worker did not answer within 120 s")
        return pipe.recv()

    def run(self, db_path: Path, skip: bool) -> list[dict[str, Any]]:
        for pipe in self.pipes:
            pipe.send((str(db_path), skip))
        for pipe in self.pipes:
            assert self._recv(pipe) == "ready"
        start_at = time.time() + 0.02 + 0.001 * self.n
        for pipe in self.pipes:
            pipe.send(start_at)
        return [self._recv(pipe) for pipe in self.pipes]

    def stop(self) -> None:
        for pipe in self.pipes:
            try:
                pipe.send(None)
            except (BrokenPipeError, OSError):
                pass
        for p in self.procs:
            p.join(timeout=10)
            if p.is_alive():
                p.terminate()


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("race") / "template.db"
    build_template(path, 50)
    return path


@pytest.fixture(scope="module", autouse=True)
def report(pytestconfig: pytest.Config) -> Any:
    yield
    if not RESULTS:
        return
    lines = ["", "R3 integrity race (separate processes, own connections, WAL + busy_timeout 5000)",
             f"{'mode':<14}{'N':>4}{'reps':>6}{'won':>6}{'taken':>8}{'busy':>6}{'1-winner reps':>15}"
             f"{'double':>8}{'max spread ms':>15}{'secs':>7}"]
    for r in RESULTS:
        lines.append(f"{r['mode']:<14}{r['n']:>4}{r['reps']:>6}{r['won']:>6}{r['taken']:>8}{r['busy']:>6}"
                     f"{r['one_winner_reps']:>15}{r['double']:>8}{r['max_spread_ms']:>15.1f}{r['secs']:>7.1f}")
    text = "\n".join(lines)
    capman = pytestconfig.pluginmanager.getplugin("capturemanager")
    with capman.global_and_fixture_disabled():
        print(text)
    out = Path(os.environ.get("INTEGRITY_REPORT", "")) if os.environ.get("INTEGRITY_REPORT") else None
    if out:
        out.write_text(text + "\n")


@pytest.mark.parametrize("n,skip", [(2, False), (10, False), (50, False), (10, True)],
                         ids=["checked-2", "checked-10", "checked-50", "index_only-10"])
def test_integrity_race(template: Path, tmp_path: Path, n: int, skip: bool) -> None:
    pool = Pool(n, mp.get_context("spawn"))
    pool.start()
    won = taken = busy = one_winner = double = 0
    max_spread = 0.0
    t0 = time.time()
    try:
        for rep in range(REPS):
            rep_db = tmp_path / f"rep{rep}.db"
            db.copy_db(template, rep_db)
            outcomes = pool.run(rep_db, skip)
            statuses = [o["status"] for o in outcomes]
            winners = statuses.count("BOOKED")
            won += winners
            taken += statuses.count("SLOT_TAKEN")
            busy += sum(o["busy"] for o in outcomes)
            starts = [o["started"] for o in outcomes]
            max_spread = max(max_spread, (max(starts) - min(starts)) * 1000)
            with db.connection(rep_db) as conn:
                integ = engine.integrity_report(conn)
                active = db.row(conn, "SELECT COUNT(*) AS n FROM appointments WHERE slot_id=? AND "
                                      "appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')",
                                (TARGET_SLOT,))
            double += integ["double_bookings"]
            assert winners == 1, f"rep {rep}: {statuses}"
            assert statuses.count("SLOT_TAKEN") == n - 1, f"rep {rep}: {statuses}"
            assert active is not None and active["n"] == 1 and integ["ok"], f"rep {rep}: {integ}"
            one_winner += 1
            for suffix in ("", "-wal", "-shm"):
                Path(str(rep_db) + suffix).unlink(missing_ok=True)
    finally:
        pool.stop()
        RESULTS.append({"mode": "index_only" if skip else "checked", "n": n, "reps": REPS, "won": won,
                        "taken": taken, "busy": busy, "one_winner_reps": one_winner, "double": double,
                        "max_spread_ms": max_spread, "secs": time.time() - t0})
    assert one_winner == REPS and double == 0
