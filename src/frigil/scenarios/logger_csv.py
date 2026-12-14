"""Adapter for a temperature logger's CSV export.

Digital data loggers export a table of time-stamped temperatures, but every vendor names and formats the
columns differently. Instead of guessing, the site describes its export once in a small JSON mapping file
(see ``examples/logger-mapping.example.json``) and Frigil turns each row into one telemetry trigger.

Rules, so that nothing is invented:

* every row becomes exactly one reading event, in file order, with its source row number;
* values are passed through as text; the normal telemetry validator decides what is usable;
* a timestamp without a timezone is only accepted if the mapping declares the logger's UTC offset;
  Frigil never assumes one;
* no inventory is attached: the export says nothing about which lots were inside, so none are invented;
* the file is untrusted data, read with a size limit and never executed.
"""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from frigil.domain.telemetry import parse_ts
from frigil.scenarios.model import Event, Scenario, Unit
from frigil.scenarios.trap_pack import _read_untrusted

_OFFSET = re.compile(r"^[+-]\d{2}:\d{2}$")
REQUIRED_KEYS = {"timestamp", "temperature"}


def load_mapping(path: Path) -> dict[str, Any]:
    mapping = json.loads(path.read_text(encoding="utf-8"))
    missing = REQUIRED_KEYS - set(mapping)
    if missing:
        raise ValueError(f"mapping {path.name} lacks {sorted(missing)}")
    offset = mapping.get("utc_offset")
    if offset is not None and not _OFFSET.match(str(offset)):
        raise ValueError("utc_offset must look like +01:00 or -05:00")
    if mapping.get("temp_unit", "C") not in ("C", "F") and "temp_unit_column" not in mapping:
        raise ValueError("temp_unit must be C or F (or name a temp_unit_column)")
    return mapping


def _timestamp(row: dict[str, str], mapping: dict[str, Any]) -> str:
    cols = mapping["timestamp"] if isinstance(mapping["timestamp"], list) else [mapping["timestamp"]]
    raw = " ".join((row.get(c) or "").strip() for c in cols).strip()
    fmt = mapping.get("timestamp_format")
    if not raw:
        return ""
    if fmt:
        try:
            ts = datetime.strptime(raw, fmt)
        except ValueError:
            return raw  # left as written: the validator rejects it and the report shows the original text
    else:
        parsed, _ = parse_ts(raw)
        if parsed:
            return raw
        try:
            ts = datetime.fromisoformat(raw)
        except ValueError:
            return raw
    if ts.tzinfo is not None:
        return ts.isoformat()
    offset = mapping.get("utc_offset")
    if not offset:
        return ts.isoformat()  # no timezone and none declared: the validator flags MISSING_TIMEZONE
    return ts.isoformat() + offset


def logger_csv_scenario(csv_path: Path, mapping_path: Path, profile_id: str | None, unit_id: str = "FR-01",
                        unit_label: str | None = None) -> Scenario:
    mapping = load_mapping(mapping_path)
    text = _read_untrusted(csv_path)
    delimiter = mapping.get("delimiter", ",")
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
    header = [h.strip().lstrip("\ufeff") for h in (reader.fieldnames or [])]
    wanted = (mapping["timestamp"] if isinstance(mapping["timestamp"], list) else [mapping["timestamp"]]) + [mapping["temperature"]]
    absent = [c for c in wanted if c not in header]
    if absent:
        raise ValueError(f"{csv_path.name}: columns {absent} named in the mapping are not in the file header {header}")
    sensor_col, sensor_fixed = mapping.get("sensor_id_column"), mapping.get("sensor_id", "logger-1")
    events: list[Event] = []
    clock: datetime | None = None
    first_valid: datetime | None = None
    rows = [{(k or "").strip().lstrip("\ufeff"): v for k, v in r.items()} for r in reader]
    stamps = [_timestamp(r, mapping) for r in rows]
    for s in stamps:
        p, _ = parse_ts(s)
        if p:
            first_valid = p
            break
    if rows and first_valid is None:
        raise ValueError(f"{csv_path.name}: no row has a usable timestamp with a timezone; declare utc_offset in "
                         "the mapping if the logger exports local time; refused")
    for i, (row, ts) in enumerate(zip(rows, stamps)):
        parsed, _ = parse_ts(ts)
        if parsed and (clock is None or parsed > clock):
            clock = parsed
        unit = (row.get(mapping["temp_unit_column"]) or "").strip() if mapping.get("temp_unit_column") else mapping.get("temp_unit", "C")
        events.append(Event(
            f"CSV{i + 2:05d}", "reading", (clock or first_valid).isoformat().replace("+00:00", "Z"),
            {"sensor_id": (row.get(sensor_col) or "").strip() if sensor_col else sensor_fixed, "unit_id": unit_id,
             "timestamp": ts, "temp": (row.get(mapping["temperature"]) or "").strip(), "unit": unit,
             "source_row": i + 2, "source_file": csv_path.name},
        ))
    return Scenario(
        scenario_id=f"CSV:{csv_path.name}",
        title=f"Logger export: {csv_path.name}",
        description=("Temperature logger CSV export mapped with " + mapping_path.name + ". Each row is one telemetry "
                     "trigger. The export lists no inventory, so no lots are registered and no stock action is possible."),
        default_profile=profile_id,
        primary_unit=unit_id,
        units=[Unit(unit_id, unit_label or f"{unit_id} (logger export)", "primary", None, None)],
        lots=[],
        events=events,
        context={"door": None, "power": None, "equipment": None, "neighbor": None, "backup": None,
                 "history": {"prior_episodes": []}},
        expected={},
        source="logger-csv",
        attribution=None,
    )
