"""风险指标:规则命中、取证/情报耗时、GoPlus 调用与失败计数。"""

import pytest

from did_ai_agent.app import build_runtime
from did_ai_agent.config import Settings
from did_ai_agent.intel import GoPlusIntel
from did_ai_agent.metrics import Metrics
from did_ai_agent.risk.source import TxNotFound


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


def test_rule_and_provider_metrics(tmp_path):
    rt = runtime(intel_db=str(tmp_path / "intel.sqlite"))
    rt.risk.analyze(tx_hash="0xapprove01")
    text = rt.metrics.render()
    assert (
        'risk_rule_finding_total{rule_id="unlimited-approval-unverified",severity="high"} 1' in text
    )
    assert 'risk_rule_finding_total{rule_id="unverified-contract",severity="medium"} 1' in text
    assert 'risk_provider_latency_ms_count{provider="rpc"} 1' in text
    assert 'risk_provider_latency_ms_count{provider="intel"} 1' in text


def test_provider_error_metric(tmp_path):
    class Failing:
        def fetch(self, tx_hash, chain_id):
            raise TxNotFound("no such tx")

    rt = runtime(risk_source="rpc")
    rt.fact_source = Failing()
    with pytest.raises(TxNotFound):
        rt.risk.analyze(tx_hash="0x" + "ab" * 32)
    text = rt.metrics.render()
    assert 'risk_provider_errors_total{error="TxNotFound",provider="rpc"} 1' in text


def test_goplus_check_metrics(tmp_path):
    from did_ai_agent.intel import IntelStore
    from did_ai_agent.risk.facts import TxFacts
    from tests.test_goplus import A, RoutingHTTP, _facts, anon

    metrics = Metrics()
    store = IntelStore.open(tmp_path / "intel.sqlite", create=True)
    intel = GoPlusIntel(
        store,
        anon(RoutingHTTP(token_flags={"is_honeypot": "1"}, phishing=1)),
        metrics=metrics,
    )
    facts = _facts(
        contracts={A: {"address": A, "is_contract": True, "verified": True}},
        origin="https://phish.example/claim",
        origin_domain="phish.example",
        origin_flagged=False,
        origin_intel_loaded=False,
    )
    enriched = intel.enrich(facts)
    assert isinstance(enriched, TxFacts)
    text = metrics.render()
    assert 'goplus_checks_total{kind="address",result="miss"} 2' in text
    assert 'goplus_checks_total{kind="token",result="hit"} 1' in text
    assert 'goplus_checks_total{kind="phishing",result="hit"} 1' in text
