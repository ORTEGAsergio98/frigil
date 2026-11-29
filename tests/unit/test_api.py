from fastapi.testclient import TestClient

from frigil.api.app import create_app


def test_api_contract(settings, tmp_path):
    (tmp_path / "traces" / "sub").mkdir(parents=True)
    (tmp_path / "traces" / "sub" / "run-x_S01.jsonl").write_text('{"record": "run"}\n')
    client = TestClient(create_app())
    meta = client.get("/api/meta").json()
    assert {p["profile_id"] for p in meta["profiles"]} == {"SYN-ALPHA", "SYN-BETA"}
    assert meta["planners"] == {"rules": True, "llm": False}
    assert "api_key" not in str(meta).lower()
    assert client.post("/api/runs", json={"scenario_id": "S01", "queue": "x"}).status_code == 422
    assert client.post("/api/runs", json={"scenario_id": "S01", "planner": "llm"}).status_code == 400
    assert client.post("/api/runs", json={"scenario_id": "NOPE"}).status_code == 404
    assert [t["name"] for t in client.get("/api/traces").json()] == ["sub/run-x_S01.jsonl"]
    assert client.get("/api/traces/sub/run-x_S01.jsonl").status_code == 200
    assert client.get("/api/traces/sub/../../pyproject.toml").status_code == 404
    k = client.post("/api/kill", json={"reason": "test"}).json()
    assert k["engaged"]
    assert client.post("/api/runs", json={"scenario_id": "S01"}).status_code == 409
    assert not client.post("/api/kill/rearm", json={}).json()["engaged"]


def test_actions_cannot_be_triggered_from_another_site(settings):
    """A hidden form on another web page cannot start, stop or re-arm anything (no JSON, no CORS preflight),
    and a DNS-rebinding page addressing the console by another host name is refused."""
    client = TestClient(create_app())
    for path, data in (("/api/runs", '{"scenario_id": "S01"}'), ("/api/kill", '{"reason": "x"}'), ("/api/kill/rearm", "")):
        for ctype in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
            r = client.post(path, content=data, headers={"content-type": ctype})
            assert r.status_code == 415, (path, ctype, r.status_code)
    assert client.post("/api/kill/rearm").status_code == 415  # no content type at all
    assert not client.get("/api/meta").json()["kill_switch"]["engaged"]
    assert client.get("/api/meta", headers={"host": "evil.example.com"}).status_code == 400
    assert client.get("/api/meta", headers={"host": "localhost:8765"}).status_code == 200
