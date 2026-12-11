"""服务保护:API key、请求体上限、风险接口限流与报告缓存。"""

from fastapi.testclient import TestClient

from did_ai_agent.app import app, build_runtime
from did_ai_agent.config import Settings
from did_ai_agent.risk.cache import ReportCache


def runtime(**overrides):
    values = {
        "planner": "fake",
        "model": "",
        "checkpoint_backend": "memory",
        "risk_source": "fixture",
        "intel_enabled": False,
    }
    values.update(overrides)
    return build_runtime(Settings(**values))


def use(rt):
    previous = app.state.runtime
    app.state.runtime = rt
    return previous


def test_api_key_protects_service_endpoints():
    rt = runtime(service_api_key="s3cret")
    previous = use(rt)
    try:
        client = TestClient(app)
        assert client.get("/risk/intel").status_code == 401
        assert client.get("/risk/intel", headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get("/risk/intel", headers={"X-API-Key": "s3cret"}).status_code == 200
        # 探活始终公开
        assert client.get("/healthz").status_code == 200
    finally:
        app.state.runtime = previous


def test_oversized_body_is_rejected():
    rt = runtime(max_request_bytes=200)
    previous = use(rt)
    try:
        resp = TestClient(app).post("/chat", json={"session_id": "s", "message": "x" * 500})
        assert resp.status_code == 413
        assert resp.json()["error_code"] == "payload_too_large"
    finally:
        app.state.runtime = previous


def test_risk_rate_limit_when_api_key_configured():
    rt = runtime(service_api_key="k", risk_rate_limit_per_min=1)
    previous = use(rt)
    try:
        client = TestClient(app)
        headers = {"X-API-Key": "k"}
        first = client.post("/risk/analyze", json={"tx_hash": "0xswap01"}, headers=headers)
        second = client.post("/risk/analyze", json={"tx_hash": "0xswap01"}, headers=headers)
        assert first.status_code == 200
        assert second.status_code == 429
        assert second.json()["error_code"] == "rate_limited"
    finally:
        app.state.runtime = previous


def test_report_cache_returns_hit_header():
    rt = runtime(intel_enabled=False)
    previous = use(rt)
    try:
        client = TestClient(app)
        first = client.post("/risk/analyze", json={"tx_hash": "0xapprove01"})
        second = client.post("/risk/analyze", json={"tx_hash": "0xapprove01"})
        assert first.headers["X-Risk-Cache"] == "miss"
        assert second.headers["X-Risk-Cache"] == "hit"
        assert first.json()["verdict"] == second.json()["verdict"]

        metrics = client.get("/metrics").text
        assert 'risk_cache_total{result="hit"} 1' in metrics
    finally:
        app.state.runtime = previous


def test_unsigned_is_never_cached():
    rt = runtime(risk_source="fixture")
    previous = use(rt)
    try:
        resp = TestClient(app).post(
            "/risk/analyze",
            json={
                "chain_id": 1,
                "unsigned_tx": {"from": "0x" + "11" * 20, "to": "0x" + "22" * 20},
            },
        )
        assert resp.status_code == 400
        assert resp.json()["error_code"] == "unsigned_requires_rpc"
    finally:
        app.state.runtime = previous


def test_report_cache_ttl_and_lru():
    now = [0.0]
    cache = ReportCache(max_size=2, ttl_seconds=10, clock=lambda: now[0])
    report = object()
    cache.put(("a",), report)
    assert cache.get(("a",)) is report
    now[0] = 11
    assert cache.get(("a",)) is None

    cache.put(("b",), report)
    cache.put(("c",), report)
    cache.put(("d",), report)
    assert len(cache) == 2
    assert cache.get(("b",)) is None
