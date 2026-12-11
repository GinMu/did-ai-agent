"""GoPlus 恶意地址 API:签名、字段映射、token 缓存、结果缓存与降级。"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from did_ai_agent.app import app, build_runtime
from did_ai_agent.config import Settings
from did_ai_agent.intel import GoPlusClient, GoPlusError, GoPlusIntel, IntelStore, goplus_sign
from did_ai_agent.risk import analyze
from did_ai_agent.risk.facts import DecodedCall, TxFacts

A = "0x" + "11" * 20
B = "0x" + "22" * 20
C = "0x" + "33" * 20
D = "0x" + "44" * 20


class Response:
    def __init__(self, payload=None, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class FakeHTTP:
    def __init__(self, result=None, token="tok-1", expires_in=3600):
        self._result = result if result is not None else {}
        self._token = token
        self._expires_in = expires_in
        self.posts: list[dict] = []
        self.gets: list[dict] = []

    def post(self, url, json):
        self.posts.append({"url": url, "json": json})
        return Response(
            {"code": 1, "result": {"access_token": self._token, "expires_in": self._expires_in}}
        )

    def get(self, url, params=None, headers=None):
        self.gets.append({"url": url, "params": params, "headers": headers})
        return Response({"code": 1, "result": self._result})


def client(http, clock=None) -> GoPlusClient:
    return GoPlusClient(
        "key",
        "secret",
        base_url="https://goplus.test",
        client=http,
        clock=clock or (lambda: 1000.0),
    )


def test_sign_matches_documented_example():
    # 官方文档里的示例
    assert (
        goplus_sign("mBOMg20QW11BbtyH4Zh0", 1647847498, "V6aRfxlPJwN3ViJSIFSCdxPvneajuJsh")
        == "7293d385b9225b3c3f232b76ba97255d0e21063e"
    )


def test_check_maps_only_positive_fields():
    http = FakeHTTP(
        {
            "phishing_activities": "1",
            "sanctioned": "0",
            "stealing_attack": "1",
            "data_source": "GoPlus",
        }
    )
    reasons = client(http).check(A, 1)
    assert reasons == ["钓鱼活动", "盗币攻击"]
    assert http.gets[0]["url"].endswith(f"/api/v1/address_security/{A}")
    assert http.gets[0]["params"] == {"chain_id": "1"}
    assert http.gets[0]["headers"]["Authorization"] == "Bearer tok-1"


def test_access_token_is_cached():
    http = FakeHTTP({})
    go = client(http)
    go.check(A, 1)
    go.check(B, 1)
    assert len(http.posts) == 1
    assert len(http.gets) == 2


def test_access_token_is_refreshed_after_expiry():
    now = [0.0]
    http = FakeHTTP({}, expires_in=3600)
    go = client(http, clock=lambda: now[0])
    go.check(A, 1)
    now[0] = 4000.0
    go.check(B, 1)
    assert len(http.posts) == 2


def test_business_error_raises():
    class Bad(FakeHTTP):
        def get(self, url, params=None, headers=None):
            return Response({"code": 4029, "message": "quota exceeded"})

    with pytest.raises(GoPlusError, match="4029"):
        client(Bad()).check(A, 1)


def test_http_error_raises():
    class Limited(FakeHTTP):
        def get(self, url, params=None, headers=None):
            return Response(status=429)

    with pytest.raises(GoPlusError, match="HTTP 429"):
        client(Limited()).check(A, 1)


def _facts(**overrides) -> TxFacts:
    values = {
        "tx_hash": "0xabc",
        "chain_id": 1,
        "sender": D,
        "to": A,
        "calls": [DecodedCall(target=A, function="transfer", args={"to": B, "amount": "1"})],
    }
    values.update(overrides)
    return TxFacts.model_validate(values)


def _store(tmp_path: Path) -> IntelStore:
    return IntelStore.open(tmp_path / "intel.sqlite", create=True)


def test_enrich_flags_hits_and_caches(tmp_path):
    http = FakeHTTP({"phishing_activities": "1"})
    intel = GoPlusIntel(_store(tmp_path), client(http), ttl_seconds=3600)
    enriched = intel.enrich(_facts())
    assert enriched.address_flags[A].startswith("GoPlus 标记:钓鱼活动")
    assert "goplus" not in enriched.intel_missing

    calls_before = len(http.gets)
    again = intel.enrich(_facts())
    assert len(http.gets) == calls_before  # 命中缓存,不再请求
    assert again.address_flags[A]


def test_error_marks_goplus_missing(tmp_path):
    class Down(FakeHTTP):
        def get(self, url, params=None, headers=None):
            raise GoPlusError("down")

    intel = GoPlusIntel(_store(tmp_path), client(Down()))
    enriched = intel.enrich(_facts())
    assert "goplus" in enriched.intel_missing

    payload = enriched.model_dump()
    payload["simulation"] = {
        "succeeded": True,
        "asset_changes": [],
        "portfolio_value_usd": 100.0,
    }
    report = analyze(TxFacts.model_validate(payload))
    assert report.verdict.level == "unknown"
    assert "goplus" in report.meta.missing


def test_max_checks_caps_calls_per_request(tmp_path):
    http = FakeHTTP({})
    intel = GoPlusIntel(_store(tmp_path), client(http), max_checks=2, max_token_checks=0)
    calls = [DecodedCall(target=addr, function="swap", args={}) for addr in (A, B, C, D)]
    enriched = intel.enrich(_facts(calls=calls))
    assert len(http.gets) == 2
    assert "goplus" in enriched.intel_missing


def test_local_flag_wins_over_remote(tmp_path):
    http = FakeHTTP({"phishing_activities": "1"})
    intel = GoPlusIntel(_store(tmp_path), client(http))
    enriched = intel.enrich(_facts(address_flags={A: "本地库命中"}))
    assert enriched.address_flags[A] == "本地库命中"
    assert all(A not in call["url"] for call in http.gets)


def test_api_uses_goplus_for_flagged_counterparty(tmp_path):
    router = "0x4444444444444444444444444444444444444444"
    db_path = tmp_path / "intel.sqlite"
    IntelStore.open(db_path, create=True).close()
    runtime = build_runtime(
        Settings(
            planner="fake",
            model="",
            checkpoint_backend="memory",
            risk_source="fixture",
            intel_db=str(db_path),
        )
    )
    runtime.goplus = GoPlusIntel(runtime.intel, client(FakeHTTP({"phishing_activities": "1"})))
    previous = app.state.runtime
    app.state.runtime = runtime
    try:
        body = TestClient(app).post("/risk/analyze", json={"tx_hash": "0xswap01"}).json()
    finally:
        app.state.runtime = previous

    assert body["verdict"]["level"] == "critical"
    assert body["findings"][0]["rule_id"] == "dangerous-counterparty"
    assert "GoPlus" in body["findings"][0]["evidence"]["reason"]
    assert body["findings"][0]["evidence"]["address"] == router


def test_anonymous_mode_skips_token_and_authorization():
    http = FakeHTTP({"phishing_activities": "1"})
    go = GoPlusClient("", "", base_url="https://goplus.test", client=http)
    assert go.authenticated is False
    assert go.check(A, 1) == ["钓鱼活动"]
    assert http.posts == []
    assert http.gets[0]["headers"] == {}


def test_authenticated_mode_is_reported():
    go = GoPlusClient("key", "secret", client=FakeHTTP({}))
    assert go.authenticated is True


class RoutingHTTP:
    """按 URL 返回不同结果:地址 / 代币 / 钓鱼。"""

    def __init__(self, token_flags=None, phishing=0, fail_token=False, fail_phish=False):
        self.token_flags = token_flags or {}
        self.phishing = phishing
        self.fail_token = fail_token
        self.fail_phish = fail_phish
        self.gets: list[str] = []

    def get(self, url, params=None, headers=None):
        self.gets.append(url)
        if "token_security" in url:
            if self.fail_token:
                raise GoPlusError("token down")
            address = params["contract_addresses"]
            return Response({"code": 1, "result": {address: self.token_flags}})
        if "phishing_site" in url:
            if self.fail_phish:
                raise GoPlusError("phish down")
            return Response({"code": 1, "result": {"phishing_site": self.phishing}})
        return Response({"code": 1, "result": {}})

    def post(self, url, json):
        raise AssertionError("匿名模式不应该换 token")


def anon(http) -> GoPlusClient:
    return GoPlusClient("", "", base_url="https://goplus.test", client=http)


def test_token_security_maps_flags():
    http = RoutingHTTP(
        token_flags={
            "is_honeypot": "1",
            "cannot_sell_all": "0",
            "mintable": "1",
            "buy_tax": "0.6",
            "sell_tax": "0.15",
            "is_open_source": "0",
        }
    )
    flags = anon(http).token_security(A, 56)
    assert set(flags) == {"is_honeypot", "mintable", "extreme_tax", "high_tax", "closed_source"}


def test_phishing_site_check():
    assert anon(RoutingHTTP(phishing=1)).phishing_site("https://x.example") is True
    assert anon(RoutingHTTP(phishing=0)).phishing_site("https://x.example") is False


def test_enrich_token_flags_and_caches(tmp_path):
    http = RoutingHTTP(token_flags={"is_honeypot": "1", "hidden_owner": "1"})
    intel = GoPlusIntel(_store(tmp_path), anon(http), max_token_checks=1)
    facts = _facts(
        contracts={
            A: {"address": A, "is_contract": True, "verified": True},
        }
    )
    enriched = intel.enrich(facts)
    assert "is_honeypot" in enriched.token_flags[A]
    calls = len(http.gets)

    again = intel.enrich(facts)
    assert "is_honeypot" in again.token_flags[A]
    assert len(http.gets) == calls  # 缓存命中


def test_phishing_fallback_flags_origin(tmp_path):
    http = RoutingHTTP(phishing=1)
    intel = GoPlusIntel(_store(tmp_path), anon(http))
    facts = _facts(
        origin="https://new-phish.example/claim",
        origin_domain="new-phish.example",
        origin_flagged=False,
        origin_intel_loaded=True,
    )
    enriched = intel.enrich(facts)
    assert enriched.origin_flagged is True
    assert enriched.origin_source == "goplus-phishing"
    assert "goplus_phishing" not in enriched.intel_missing


def test_phishing_failure_degrades(tmp_path):
    http = RoutingHTTP(fail_phish=True)
    intel = GoPlusIntel(_store(tmp_path), anon(http))
    facts = _facts(
        origin="https://new-phish.example/claim",
        origin_domain="new-phish.example",
        origin_flagged=False,
        origin_intel_loaded=True,
    )
    enriched = intel.enrich(facts)
    assert "goplus_phishing" in enriched.intel_missing


def test_clean_remote_check_satisfies_domain_intel(tmp_path):
    http = RoutingHTTP(phishing=0)
    intel = GoPlusIntel(_store(tmp_path), anon(http))
    facts = _facts(
        origin="https://new-site.example",
        origin_domain="new-site.example",
        origin_flagged=False,
        origin_intel_loaded=False,
        contracts={A: {"address": A, "is_contract": True, "verified": True}},
        simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 100.0},
    )
    enriched = intel.enrich(facts)
    assert enriched.origin_intel_loaded is True
    assert "goplus_phishing" not in enriched.intel_missing

    report = analyze(TxFacts.model_validate(enriched.model_dump()))
    assert report.verdict.level == "info"


def test_risky_address_is_persisted_locally(tmp_path):
    db = _store(tmp_path)
    http = FakeHTTP({"phishing_activities": "1"})
    GoPlusIntel(db, client(http)).enrich(_facts())

    hit = db.flag(A, 1)
    assert hit is not None and hit.source == "goplus"
    local = db.enrich(_facts())
    assert local.address_flag_sources[A] == "goplus"
    assert "钓鱼活动" in local.address_flags[A]


def test_risky_token_is_persisted_locally(tmp_path):
    db = _store(tmp_path)
    http = RoutingHTTP(token_flags={"is_honeypot": "1"})
    facts = _facts(contracts={A: {"address": A, "is_contract": True, "verified": True}})
    GoPlusIntel(db, anon(http), max_token_checks=1).enrich(facts)

    assert db.token_risk(A, 1) == ["is_honeypot"]
    assert db.stats()["token_risks"] == 1
    local = db.enrich(facts)
    assert local.token_flags[A] == ["is_honeypot"]


def test_phishing_domain_is_persisted_locally(tmp_path):
    db = _store(tmp_path)
    http = RoutingHTTP(phishing=1)
    facts = _facts(
        origin="https://new-phish.example/claim",
        origin_domain="new-phish.example",
        origin_flagged=False,
        origin_intel_loaded=False,
    )
    GoPlusIntel(db, anon(http)).enrich(facts)

    hit = db.domain_flag("new-phish.example")
    assert hit is not None and hit.source == "goplus-phishing"
    local = db.enrich(facts)
    assert local.origin_flagged is True
    assert local.origin_source == "goplus-phishing"


def test_persisted_token_risk_skips_remote_call(tmp_path):
    db = _store(tmp_path)
    facts = _facts(contracts={A: {"address": A, "is_contract": True, "verified": True}})
    first = RoutingHTTP(token_flags={"is_honeypot": "1"})
    GoPlusIntel(db, anon(first), max_token_checks=1).enrich(facts)
    assert any("token_security" in url for url in first.gets)

    second = RoutingHTTP(token_flags={})
    enriched = GoPlusIntel(db, anon(second), max_token_checks=1).enrich(facts)
    assert enriched.token_flags[A] == ["is_honeypot"]
    assert not any("token_security" in url for url in second.gets)


def test_cache_hits_are_persisted_too(tmp_path):
    db = _store(tmp_path)
    db.put_remote_check(A, 1, "goplus-token", ["is_honeypot"], 3600)
    db.put_remote_check("cached-phish.example", 0, "goplus-phishing", ["phishing"], 3600)
    facts = _facts(
        contracts={A: {"address": A, "is_contract": True, "verified": True}},
        origin="https://cached-phish.example/claim",
        origin_domain="cached-phish.example",
        origin_flagged=False,
        origin_intel_loaded=False,
    )
    GoPlusIntel(db, anon(RoutingHTTP()), max_token_checks=1).enrich(facts)

    assert db.token_risk(A, 1) == ["is_honeypot"]
    assert db.domain_flag("cached-phish.example") is not None
