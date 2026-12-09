"""`POST /risk/analyze`:fixture 取证 → 规则 → 报告(离线可跑)。"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from did_ai_agent.app import app, build_runtime
from did_ai_agent.config import Settings

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "fixtures" / "risk"
client = TestClient(app)


def _runtime(**overrides):
    values = {
        "planner": "fake",
        "model": "",
        "checkpoint_backend": "memory",
        "risk_source": "fixture",
        "risk_fixtures": str(FIXTURES),
    }
    values.update(overrides)
    return build_runtime(Settings(**values))


@pytest.fixture
def rt():
    previous = app.state.runtime
    app.state.runtime = _runtime()
    try:
        yield app.state.runtime
    finally:
        app.state.runtime = previous


def _analyze(tx_hash: str, chain_id: int = 1):
    return client.post("/risk/analyze", json={"tx_hash": tx_hash, "chain_id": chain_id})


def test_unlimited_approval_report(rt):
    resp = _analyze("0xapprove01")
    assert resp.status_code == 200
    body = resp.json()
    assert body["tx_hash"] == "0xapprove01"
    assert body["verdict"]["level"] == "high"
    assert body["findings"][0]["rule_id"] == "unlimited-approval-unverified"
    assert body["findings"][0]["evidence"]["spender"].startswith("0x")
    assert body["meta"]["rules_version"]


def test_clean_swap_is_info(rt):
    body = _analyze("0xswap01").json()
    assert body["verdict"]["level"] == "info"
    assert body["findings"] == []


def test_missing_simulation_is_unknown(rt):
    body = _analyze("0xreceipt01").json()
    assert body["verdict"]["level"] == "unknown"
    assert body["meta"]["missing"] == ["simulation"]


def test_unknown_tx_returns_404(rt):
    resp = _analyze("0xdeadbeef")
    assert resp.status_code == 404
    assert resp.json()["error_code"] == "tx_not_found"


def test_bad_hash_returns_400(rt):
    resp = _analyze("../../etc/passwd")
    assert resp.status_code == 400
    assert resp.json()["error_code"] == "invalid_tx_hash"


def test_chain_mismatch_returns_404(rt):
    assert _analyze("0xapprove01", chain_id=5).status_code == 404


def test_unavailable_source_returns_503():
    previous = app.state.runtime
    app.state.runtime = _runtime(risk_source="rpc")
    try:
        resp = _analyze("0xapprove01")
    finally:
        app.state.runtime = previous
    assert resp.status_code == 503
    assert resp.json()["error_code"] == "source_unavailable"


def test_metrics_count_verdicts(rt):
    _analyze("0xapprove01")
    _analyze("0xswap01")
    text = client.get("/metrics").text
    assert 'agent_risk_analysis_total{verdict="high"} 1' in text
    assert 'agent_risk_analysis_total{verdict="info"} 1' in text


def test_chains_endpoint_lists_enabled_chains(rt):
    body = client.get("/risk/chains").json()
    assert [chain["chain_id"] for chain in body["chains"]] == [1]
    assert body["chains"][0]["has_metadata"] is True


def test_chains_endpoint_reflects_configuration():
    previous = app.state.runtime
    app.state.runtime = _runtime(risk_chains="1,56")
    try:
        body = client.get("/risk/chains").json()
    finally:
        app.state.runtime = previous
    ids = [chain["chain_id"] for chain in body["chains"]]
    assert ids == [1, 56]
    assert next(c for c in body["chains"] if c["chain_id"] == 56)["has_metadata"] is False
