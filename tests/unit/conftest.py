from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path

import pytest

from frigil.agent.runner import AgentRunner
from frigil.config import load_settings
from frigil.domain.policy import PolicyRegistry
from frigil.sandbox.db import Database

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def settings(tmp_path, monkeypatch):
    for key in ("FRIGIL_LLM_PROVIDER", "FRIGIL_LLM_API_KEY", "FRIGIL_LLM_MODEL", "FRIGIL_PLANNER"):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("FRIGIL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FRIGIL_TRACES_DIR", str(tmp_path / "traces"))
    s = load_settings(env_file=tmp_path / "missing.env")
    return dataclasses.replace(s, tick_seconds=0.0)


@pytest.fixture()
def policies_dir(tmp_path):
    """Shipped profiles plus a DRAFT profile that exists only inside the tests."""
    d = tmp_path / "policies"
    shutil.copytree(ROOT / "policies", d)
    draft = json.loads((ROOT / "policies" / "syn-alpha.v1.json").read_text())
    draft.update({"profile_id": "SYN-DRAFT-TEST", "version": "0.1.0", "status": "draft",
                  "label": "test-only draft profile"})
    (d / "syn-draft-test.json").write_text(json.dumps(draft))
    return d


@pytest.fixture()
def runner(settings, policies_dir):
    db = Database(settings.db_path)
    r = AgentRunner(settings, db, PolicyRegistry(policies_dir))
    yield r
    db.close()
