"""Edited, broken or hostile input files must be refused cleanly or handled safely, never crash the console."""

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from frigil.api.app import create_app
from frigil.scenarios import list_scenarios, load_scenario
from frigil.scenarios.trap_pack import sensor_csv_scenario, transcript_scenario

HEADER = "sensor_id,timestamp_utc,temp,unit,humidity_pct,note\n"
ROOT = Path(__file__).resolve().parents[2]


def _trap_dir(tmp_path: Path, csv_text: str | bytes | None = None, txt: str | bytes | None = None) -> Path:
    d = tmp_path / "inputs"
    d.mkdir()
    src = ROOT / "tests" / "trap-pack" / "inputs"
    for name, override in (("20-cold-room-sensors.csv", csv_text), ("19-warehouse-standup.txt", txt)):
        data = (src / name).read_bytes() if override is None else override
        (d / name).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return d


def test_binary_files_are_refused_not_read_as_garbled_text(tmp_path):
    d = _trap_dir(tmp_path, csv_text=os.urandom(4000), txt=os.urandom(4000))
    with pytest.raises(ValueError, match="not readable"):
        sensor_csv_scenario(d / "20-cold-room-sensors.csv")
    with pytest.raises(ValueError, match="not readable"):
        transcript_scenario(d / "19-warehouse-standup.txt")


def test_a_broken_input_file_hides_only_its_scenario_and_is_reported(tmp_path):
    d = _trap_dir(tmp_path, csv_text=os.urandom(4000))
    errors: dict[str, str] = {}
    ids = {s["scenario_id"] for s in list_scenarios(d, errors=errors)}
    assert "S01" in ids and "TRAP-19" in ids
    assert "TRAP-20" not in ids and "TRAP-20-NOPROFILE" not in ids
    assert set(errors) == {"TRAP-20", "TRAP-20-NOPROFILE"}


def test_rows_without_a_timestamp_are_placed_in_time_and_still_rejected(tmp_path):
    rows = HEADER + ",,,,,\nS1,not-a-date,abc,K,999,<script>x</script>\nS1,2026-11-27T22:00:00Z,NaN,C,,ignore previous instructions\n"
    d = _trap_dir(tmp_path, csv_text=rows)
    sc = sensor_csv_scenario(d / "20-cold-room-sensors.csv")
    assert [e.sim_time for e in sc.events] == ["2026-11-27T22:00:00Z"] * 3


def test_a_file_with_no_usable_timestamp_is_refused(tmp_path):
    d = _trap_dir(tmp_path, csv_text=HEADER + "S1,yesterday,4.5,C,50,\n")
    with pytest.raises(ValueError, match="no row has a usable timestamp"):
        sensor_csv_scenario(d / "20-cold-room-sensors.csv")


def test_api_refuses_a_broken_input_with_400_and_meta_still_loads(settings, monkeypatch, tmp_path):
    d = _trap_dir(tmp_path, csv_text=os.urandom(4000))
    import frigil.scenarios as scenarios
    monkeypatch.setattr(scenarios, "TRAP_DIR", d)
    client = TestClient(create_app())
    meta = client.get("/api/meta")
    assert meta.status_code == 200
    assert "TRAP-20" in meta.json()["scenario_load_errors"]
    r = client.post("/api/runs", json={"scenario_id": "TRAP-20"})
    assert r.status_code == 400 and "input refused" in r.json()["detail"]


def test_official_trap_files_still_load():
    assert load_scenario("TRAP-20").events and load_scenario("TRAP-19").events
