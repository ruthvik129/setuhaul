"""Facility rules from the database (R4) and ranking weights from rules.yaml (M3).

facility_rules rows are mapped by rule_type to a parser. Unknown rule types are kept
in `unknown` so the audit can report them instead of silently ignoring them.
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import yaml

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class FacilityRules:
    facility_id: str
    open_hhmm: str
    close_hhmm: str
    checkin_grace_min: int
    reefer_requires_reefer_dock: bool = False
    heavy_dock_above_kg: int | None = None
    last_new_start_hhmm: str | None = None
    no_show_grace_min: int | None = None
    checkin_early_limit_min: int | None = None
    rule_ids: dict[str, str] = field(default_factory=dict)  # attribute -> RULE id (for reason text)
    unknown: list[str] = field(default_factory=list)


def _bool(v: str) -> bool:
    return v.strip().upper() in {"TRUE", "1", "YES", "Y"}


# rule_type -> (attribute, parser)
CHECKERS: dict[str, tuple[str, Callable[[str], Any]]] = {
    "REEFER_DOCK_REQUIRED": ("reefer_requires_reefer_dock", _bool),
    "HEAVY_DOCK_REQUIRED_KG": ("heavy_dock_above_kg", int),
    "LAST_NEW_START_TIME": ("last_new_start_hhmm", str.strip),
    "NO_SHOW_GRACE_MIN": ("no_show_grace_min", int),
    "CHECKIN_EARLY_LIMIT_MIN": ("checkin_early_limit_min", int),
}


def load_facility_rules(conn: sqlite3.Connection, facility_id: str) -> FacilityRules:
    f = conn.execute(
        "SELECT facility_id, open_time, close_time, checkin_grace_min FROM facilities WHERE facility_id=?",
        (facility_id,),
    ).fetchone()
    if f is None:
        raise KeyError(f"unknown facility {facility_id}")
    rules = FacilityRules(f["facility_id"], f["open_time"], f["close_time"], f["checkin_grace_min"])
    for r in conn.execute(
        "SELECT rule_id, rule_type, rule_value FROM facility_rules WHERE facility_id=? AND active_flag=1",
        (facility_id,),
    ):
        spec = CHECKERS.get(r["rule_type"])
        if spec is None:
            rules.unknown.append(r["rule_id"])
            continue
        attr, parse = spec
        setattr(rules, attr, parse(r["rule_value"]))
        rules.rule_ids[attr] = r["rule_id"]
    return rules


@lru_cache(maxsize=4)
def _load_yaml(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def weights() -> dict[str, Any]:
    return _load_yaml(os.environ.get("SETUHAUL_RULES_YAML", str(ROOT / "rules.yaml")))


def regulated_match(category: str | None) -> str | None:
    """The regulated-cargo term (rules.yaml regulated_product_categories) found in a product category, or None.
    Case-insensitive; a term must start at a word boundary, so "arms" does not match "farms", while a plural or
    suffix after it is allowed ("chemicals", "explosives"). List compound words such as "firearm" explicitly."""
    text = (category or "").lower()
    for w in weights().get("regulated_product_categories") or []:
        term = str(w).lower().strip()
        if term and re.search(rf"(?<![a-z]){re.escape(term)}", text):
            return str(w)
    return None
