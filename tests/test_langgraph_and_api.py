from fastapi.testclient import TestClient

from src.ai.agentic_loop import build_kill_agent_graph
from src.api import app


def test_langgraph_stategraph_compiles_with_expected_nodes():
    compiled = build_kill_agent_graph()
    nodes = set(compiled.get_graph().nodes.keys())
    assert {"planner", "generator", "verifier", "equivalence_classifier"}.issubset(nodes)


def test_fastapi_health_and_ui_routes():
    client = TestClient(app)
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["agent_engine"] == "langgraph-stategraph"

    page = client.get("/")
    assert page.status_code == 200
    assert "FaultForge" in page.text


def test_fastapi_analyze_endpoint_end_to_end():
    client = TestClient(app)
    resp = client.post(
        "/api/analyze",
        json={
            "target_code": "def is_adult(age: int) -> bool:\n    return age > 18\n",
            "test_code": "from target_module import is_adult\ndef test_a():\n    assert is_adult(25) is True\n",
            "ai_pitfalls": True,
            "ai_mode": "agentic",
            "ai_provider": "heuristic",
            "max_agent_iters": 2,
            "workers": 1,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["summary"]["total_mutants"] >= 2
    assert body["ai_pitfalls"]["tests_verified_kills"] >= 1
