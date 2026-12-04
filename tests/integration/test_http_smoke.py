"""HTTP endpoint smoke test: the FastAPI app in-process (TestClient, no real port), no model weights.

Exercises routing, the auth dependency (HTTPBearer + header alias) and JSON responses under the locked
fastapi/starlette/httpx versions (Assayer 1A r3, F4). The startup event is not run (it builds the lifecycle
scheduler and the embedder); detect_mode needs neither.
"""

import pytest
from fastapi.testclient import TestClient

KEY = "smoke-test-key"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path))
    import src.mcp.http_server as hs

    monkeypatch.setattr(hs, "MCP_API_KEY", KEY)
    monkeypatch.setattr(hs, "ALLOW_UNAUTHENTICATED_TOOLS", False)
    return TestClient(hs.app)


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "healthy"
    assert (
        "auth" not in body
    )  # main 3020ac4 (Railway incident A4): /health does not disclose the auth posture


def test_tool_call_detect_mode(client):
    r = client.post(
        "/tools/detect_mode",
        json={"query": "what did we decide about the release order"},
        headers={"Authorization": f"Bearer {KEY}"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert isinstance(body["mode"], str) and body["mode"]
    assert 0.0 <= float(body["confidence"]) <= 1.0


def test_tool_call_header_key_and_refusal(client):
    q = {"query": "plan the next release"}
    assert (
        client.post(
            "/tools/detect_mode", json=q, headers={"X-MCP-API-Key": KEY}
        ).status_code
        == 200
    )
    assert client.post("/tools/detect_mode", json=q).status_code == 401
    assert (
        client.post(
            "/tools/detect_mode", json=q, headers={"Authorization": "Bearer wrong"}
        ).status_code
        == 401
    )
