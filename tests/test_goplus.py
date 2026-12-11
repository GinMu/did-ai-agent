"""GoPlus:官方 SDK 封装、字段映射、token 缓存、结果缓存、落库与降级。"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from did_ai_agent.app import app, build_runtime
from did_ai_agent.config import Settings
from did_ai_agent.intel import GoPlusClient, GoPlusError, GoPlusIntel, IntelStore
from did_ai_agent.risk import analyze
from did_ai_agent.risk.facts import DecodedCall, TxFacts

A = "0x" + "11" * 20
B = "0x" + "22" * 20
C = "0x" + "33" * 20
D = "0x" + "44" * 20


class FakeSDK:
    """替身:模拟官方 SDK 的四个方法,返回 to_dict() 之后的 dict。"""

    def __init__(
        self,
        address_result=None,
        token_flags=None,
        phishing=0,
        auth_token="tok-1",
        expires_in=3600,
        error=None,
        code=1,
    ):
        self.address_result = address_result or {}
        self.token_flags = token_flags or {}
        self.phishing_flag = phishing
        self.auth_token = auth_token
        self.expires_in = expires_in
        self.error = error
        self.code = code
        self.auth_calls = 0
        self.address_calls: list[tuple[str, int]] = []
        self.token_calls: list[tuple[str, int]] = []
        self.phishing_calls: list[str] = []
        self.authorizations: list[str | None] = []

    def auth(self, app_key, app_secret):
        self.auth_calls += 1
        if self.error:
            raise self.error
        return {
            "code": self.code,
            "result": {"access_token": self.auth_token, "expires_in": self.expires_in},
        }

    def address(self, address, chain_id, authorization):
        self.address_calls.append((address, chain_id))
        self.authorizations.append(authorization)
        if self.error:
            raise self.error
        return {"code": self.code, "result": self.address_result}

    def token(self, address, chain_id, authorization):
        self.token_calls.append((address, chain_id))
        self.authorizations.append(authorization)
        if self.error:
            raise self.error
        result = {address: self.token_flags} if self.token_flags else {}
        return {"code": self.code, "result": result}

    def phishing(self, url, authorization):
        self.phishing_calls.append(url)
        self.authorizations.append(authorization)
        if self.error:
            raise self.error
        return {"code": self.code, "result": {"phishing_site": self.phishing_flag}}


def client(sdk=None, clock=None) -> GoPlusClient:
    return GoPlusClient(
        "key",
        "secret",
        sdk=sdk or FakeSDK(),
        clock=clock or (lambda: 1000.0),
    )


def anon(sdk) -> GoPlusClient:
    return GoPlusClient("", "", sdk=sdk)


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


def test_check_maps_only_positive_fields():
    sdk = FakeSDK(
        address_result={
            "phishing_activities": "1",
            "sanctioned": "0",
            "stealing_attack": "1",
            "data_source": "GoPlus",
        }
    )
    assert client(sdk).check(A, 1) == ["钓鱼活动", "盗币攻击"]
    assert sdk.address_calls == [(A, 1)]
    assert sdk.authorizations[0] == "Bearer tok-1"


def test_access_token_is_cached():
    sdk = FakeSDK()
    go = client(sdk)
    go.check(A, 1)
    go.check(B, 1)
    assert sdk.auth_calls == 1
    assert len(sdk.address_calls) == 2


def test_access_token_is_refreshed_after_expiry():
    now = [0.0]
    sdk = FakeSDK(expires_in=3600)
    go = client(sdk, clock=lambda: now[0])
    go.check(A, 1)
    now[0] = 4000.0
    go.check(B, 1)
    assert sdk.auth_calls == 2


def test_business_error_raises():
    sdk = FakeSDK(code=4029)
    with pytest.raises(GoPlusError, match="4029"):
        client(sdk).check(A, 1)


def test_sdk_error_raises():
    sdk = FakeSDK(error=RuntimeError("429"))
    with pytest.raises(GoPlusError, match="RuntimeError"):
        client(sdk).check(A, 1)


def test_enrich_flags_hits_and_caches(tmp_path):
    sdk = FakeSDK(address_result={"phishing_activities": "1"})
    intel = GoPlusIntel(_store(tmp_path), client(sdk), ttl_seconds=3600)
    enriched = intel.enrich(_facts())
    assert enriched.address_flags[A].startswith("GoPlus 标记:钓鱼活动")
    assert "goplus" not in enriched.intel_missing

    calls_before = len(sdk.address_calls)
    again = intel.enrich(_facts())
    assert len(sdk.address_calls) == calls_before  # 命中缓存,不再请求
    assert again.address_flags[A]


def test_error_marks_goplus_missing(tmp_path):
    sdk = FakeSDK(error=GoPlusError("down"))
    intel = GoPlusIntel(_store(tmp_path), client(sdk))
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
    sdk = FakeSDK()
    intel = GoPlusIntel(_store(tmp_path), client(sdk), max_checks=2, max_token_checks=0)
    calls = [DecodedCall(target=addr, function="swap", args={}) for addr in (A, B, C, D)]
    enriched = intel.enrich(_facts(calls=calls))
    assert len(sdk.address_calls) == 2
    assert "goplus" in enriched.intel_missing


def test_local_flag_wins_over_remote(tmp_path):
    sdk = FakeSDK(address_result={"phishing_activities": "1"})
    intel = GoPlusIntel(_store(tmp_path), client(sdk))
    enriched = intel.enrich(_facts(address_flags={A: "本地库命中"}))
    assert enriched.address_flags[A] == "本地库命中"
    assert A not in [address for address, _ in sdk.address_calls]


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
    runtime.goplus = GoPlusIntel(
        runtime.intel, client(FakeSDK(address_result={"phishing_activities": "1"}))
    )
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
    sdk = FakeSDK(address_result={"phishing_activities": "1"})
    go = anon(sdk)
    assert go.authenticated is False
    assert go.check(A, 1) == ["钓鱼活动"]
    assert sdk.auth_calls == 0
    assert sdk.authorizations == [None]


def test_authenticated_mode_is_reported():
    assert client(FakeSDK()).authenticated is True


def test_token_security_maps_flags():
    sdk = FakeSDK(
        token_flags={
            "is_honeypot": "1",
            "cannot_sell_all": "0",
            "mintable": "1",
            "buy_tax": "0.6",
            "sell_tax": "0.15",
            "is_open_source": "0",
        }
    )
    flags = anon(sdk).token_security(A, 56)
    assert set(flags) == {"is_honeypot", "mintable", "extreme_tax", "high_tax", "closed_source"}


def test_phishing_site_check():
    assert anon(FakeSDK(phishing=1)).phishing_site("https://x.example") is True
    assert anon(FakeSDK(phishing=0)).phishing_site("https://x.example") is False


def test_enrich_token_flags_and_caches(tmp_path):
    sdk = FakeSDK(token_flags={"is_honeypot": "1", "hidden_owner": "1"})
    intel = GoPlusIntel(_store(tmp_path), anon(sdk), max_token_checks=1)
    facts = _facts(
        contracts={
            A: {"address": A, "is_contract": True, "verified": True},
        }
    )
    enriched = intel.enrich(facts)
    assert "is_honeypot" in enriched.token_flags[A]
    calls = len(sdk.token_calls)

    again = intel.enrich(facts)
    assert "is_honeypot" in again.token_flags[A]
    assert len(sdk.token_calls) == calls  # 缓存命中


def test_phishing_fallback_flags_origin(tmp_path):
    sdk = FakeSDK(phishing=1)
    intel = GoPlusIntel(_store(tmp_path), anon(sdk))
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
    sdk = FakeSDK(error=GoPlusError("down"))
    intel = GoPlusIntel(_store(tmp_path), anon(sdk))
    facts = _facts(
        origin="https://new-phish.example/claim",
        origin_domain="new-phish.example",
        origin_flagged=False,
        origin_intel_loaded=True,
    )
    enriched = intel.enrich(facts)
    assert "goplus_phishing" in enriched.intel_missing


def test_clean_remote_check_satisfies_domain_intel(tmp_path):
    sdk = FakeSDK(phishing=0)
    intel = GoPlusIntel(_store(tmp_path), anon(sdk))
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
    sdk = FakeSDK(address_result={"phishing_activities": "1"})
    GoPlusIntel(db, client(sdk)).enrich(_facts())

    hit = db.flag(A, 1)
    assert hit is not None and hit.source == "goplus"
    local = db.enrich(_facts())
    assert local.address_flag_sources[A] == "goplus"
    assert "钓鱼活动" in local.address_flags[A]


def test_risky_token_is_persisted_locally(tmp_path):
    db = _store(tmp_path)
    sdk = FakeSDK(token_flags={"is_honeypot": "1"})
    facts = _facts(contracts={A: {"address": A, "is_contract": True, "verified": True}})
    GoPlusIntel(db, anon(sdk), max_token_checks=1).enrich(facts)

    assert db.token_risk(A, 1) == ["is_honeypot"]
    assert db.stats()["token_risks"] == 1
    local = db.enrich(facts)
    assert local.token_flags[A] == ["is_honeypot"]


def test_phishing_domain_is_persisted_locally(tmp_path):
    db = _store(tmp_path)
    sdk = FakeSDK(phishing=1)
    facts = _facts(
        origin="https://new-phish.example/claim",
        origin_domain="new-phish.example",
        origin_flagged=False,
        origin_intel_loaded=False,
    )
    GoPlusIntel(db, anon(sdk)).enrich(facts)

    hit = db.domain_flag("new-phish.example")
    assert hit is not None and hit.source == "goplus-phishing"
    local = db.enrich(facts)
    assert local.origin_flagged is True
    assert local.origin_source == "goplus-phishing"


def test_persisted_token_risk_skips_remote_call(tmp_path):
    db = _store(tmp_path)
    facts = _facts(contracts={A: {"address": A, "is_contract": True, "verified": True}})
    first = FakeSDK(token_flags={"is_honeypot": "1"})
    GoPlusIntel(db, anon(first), max_token_checks=1).enrich(facts)
    assert first.token_calls

    second = FakeSDK()
    enriched = GoPlusIntel(db, anon(second), max_token_checks=1).enrich(facts)
    assert enriched.token_flags[A] == ["is_honeypot"]
    assert second.token_calls == []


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
    GoPlusIntel(db, anon(FakeSDK()), max_token_checks=1).enrich(facts)

    assert db.token_risk(A, 1) == ["is_honeypot"]
    assert db.domain_flag("cached-phish.example") is not None
