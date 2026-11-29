from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Iterator

import pytest

BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import os  # noqa: E402

os.environ["SETUHAUL_WARM_UP"] = "0"  # tests never call a real model, even with a key in the shell

from setuhaul import clock, db, engine  # noqa: E402

DEMO_NOW = "2026-08-04T10:42:00+05:30"


@pytest.fixture(autouse=True)
def frozen_clock() -> Iterator[None]:
    clock.set_now(DEMO_NOW, frozen=True)
    yield
    clock.set_now(DEMO_NOW, frozen=True)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "work.db"
    db.fresh_from_seed(path)
    return path


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(db_path)
    yield c
    c.close()


@pytest.fixture
def booted(conn: sqlite3.Connection) -> sqlite3.Connection:
    engine.bootstrap(conn)
    return conn
