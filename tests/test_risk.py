"""B 线规则与聚合:纯函数,不联网、不碰模型。"""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from did_ai_agent.risk import Severity, TxFacts, analyze

TOKEN = "0x1111111111111111111111111111111111111111"
SPENDER = "0x2222222222222222222222222222222222222222"
VERIFIED = "0x4444444444444444444444444444444444444444"
MAX_UINT = str(2**256 - 1)


def facts(**overrides: Any) -> TxFacts:
    base: dict[str, Any] = {
        "tx_hash": "0xtest",
        "chain_id": 1,
        "status": "success",
        "sender": "0x3333333333333333333333333333333333333333",
        "to": TOKEN,
        "value_wei": "0",
        "calls": [],
        "contracts": {},
        "simulation": None,
        "tool_versions": {"fixture": "1"},
    }
    base.update(overrides)
    return TxFacts.model_validate(base)


def approve(amount: str = MAX_UINT, target: str = TOKEN) -> dict[str, Any]:
    return {
        "target": target,
        "selector": "0x095ea7b3",
        "function": "approve",
        "args": {"spender": SPENDER, "amount": amount},
    }


def test_unlimited_approval_to_unverified_contract_is_high():
    report = analyze(
        facts(
            calls=[approve()],
            contracts={
                TOKEN: {"address": TOKEN, "name": "Fake USDC", "verified": False},
                SPENDER: {"address": SPENDER, "is_contract": True, "verified": False},
            },
        )
    )
    assert report.verdict.level == "high"
    assert [finding.rule_id for finding in report.findings] == [
        "unlimited-approval-unverified",
        "unverified-contract",
    ]
    top = report.findings[0]
    assert top.severity is Severity.HIGH
    assert top.evidence["spender"] == SPENDER
    assert top.evidence["verified"] is False


def test_unlimited_approval_to_verified_contract_is_not_flagged():
    report = analyze(
        facts(
            calls=[approve()],
            contracts={
                TOKEN: {"address": TOKEN, "verified": True},
                SPENDER: {"address": SPENDER, "is_contract": True, "verified": True},
            },
            simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 1000.0},
        )
    )
    assert report.findings == []
    assert report.verdict.level == "info"


def test_finite_approval_is_not_flagged():
    report = analyze(
        facts(
            calls=[approve(amount="1000000")],
            contracts={TOKEN: {"address": TOKEN, "verified": False}},
        )
    )
    assert [finding.rule_id for finding in report.findings] == ["unverified-contract"]


def test_semantic_unlimited_amount_is_recognised():
    report = analyze(
        facts(
            calls=[approve(amount="unlimited")],
            contracts={
                TOKEN: {"address": TOKEN, "verified": False},
                SPENDER: {"address": SPENDER, "is_contract": True, "verified": False},
            },
        )
    )
    assert report.findings[0].rule_id == "unlimited-approval-unverified"


def test_unverified_contract_interaction_is_medium():
    report = analyze(
        facts(
            calls=[{"target": TOKEN, "function": "swap", "args": {}}],
            contracts={TOKEN: {"address": TOKEN, "verified": False}},
        )
    )
    assert report.verdict.level == "medium"
    assert report.findings[0].rule_id == "unverified-contract"


def test_net_outflow_above_threshold_is_high():
    report = analyze(
        facts(
            calls=[{"target": VERIFIED, "function": "transfer", "args": {}}],
            contracts={VERIFIED: {"address": VERIFIED, "verified": True}},
            simulation={
                "succeeded": True,
                "asset_changes": [
                    {"symbol": "USDC", "delta": "-900", "usd_value": -900.0},
                    {"symbol": "ETH", "delta": "0.01", "usd_value": 10.0},
                ],
                "portfolio_value_usd": 1000.0,
            },
        )
    )
    assert report.verdict.level == "high"
    finding = next(f for f in report.findings if f.rule_id == "asset-net-outflow")
    assert finding.evidence["ratio"] == 0.9


def test_net_outflow_below_threshold_is_not_flagged():
    report = analyze(
        facts(
            calls=[{"target": VERIFIED, "function": "swap", "args": {}}],
            contracts={VERIFIED: {"address": VERIFIED, "verified": True}},
            simulation={
                "succeeded": True,
                "asset_changes": [{"symbol": "USDC", "delta": "-500", "usd_value": -500.0}],
                "portfolio_value_usd": 1000.0,
            },
        )
    )
    assert report.verdict.level == "info"


def test_missing_simulation_degrades_to_unknown():
    report = analyze(
        facts(
            calls=[{"target": VERIFIED, "function": "swap", "args": {}}],
            contracts={VERIFIED: {"address": VERIFIED, "verified": True}},
            simulation=None,
        )
    )
    assert report.verdict.level == "unknown"
    assert report.meta.missing == ["simulation"]
    assert "无法评估" in report.verdict.summary


def test_missing_contract_metadata_degrades_to_unknown():
    report = analyze(facts(calls=[approve()], contracts={}))
    assert report.verdict.level == "unknown"
    assert "contract_verification" in report.meta.missing


def test_failed_transaction_is_info():
    report = analyze(facts(status="failed", calls=[approve()]))
    assert report.verdict.level == "info"
    assert report.findings == []


def test_report_is_deterministic():
    tx = facts(
        calls=[approve()],
        contracts={TOKEN: {"address": TOKEN, "verified": False}},
        simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 100.0},
    )
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    first = analyze(tx, evaluated_at=moment).model_dump(mode="json")
    second = analyze(tx, evaluated_at=moment).model_dump(mode="json")
    assert first == second
    assert first["meta"]["rules_version"]


FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "risk"


@pytest.mark.parametrize(
    ("name", "level"),
    [
        ("0xapprove01", "high"),
        ("0xdrain01", "high"),
        ("0xswap01", "info"),
        ("0xreceipt01", "unknown"),
    ],
)
def test_demo_fixtures_keep_their_expected_verdict(name, level):
    """演示数据也是回归数据:改规则时这四个结论必须仍然成立。"""
    payload = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    assert analyze(TxFacts.model_validate(payload)).verdict.level == level


def test_flagged_to_address_is_critical_with_evidence():
    report = analyze(
        facts(
            to=SPENDER,
            calls=[],
            simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 100.0},
            address_flags={SPENDER: "ScamSniffer 钓鱼地址库"},
            address_labels={SPENDER: "Phishing Wallet"},
        )
    )
    assert report.verdict.level == "critical"
    finding = report.findings[0]
    assert finding.rule_id == "dangerous-counterparty"
    assert finding.severity is Severity.CRITICAL
    assert finding.evidence["role"] == "to"
    assert finding.evidence["label"] == "Phishing Wallet"
    assert report.labels[SPENDER] == "Phishing Wallet"


def test_flagged_spender_is_critical():
    report = analyze(
        facts(
            calls=[approve()],
            contracts={TOKEN: {"address": TOKEN, "verified": True}},
            simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 100.0},
            address_flags={SPENDER: "钓鱼 spender"},
        )
    )
    assert report.verdict.level == "critical"
    assert any(
        finding.rule_id == "dangerous-counterparty" and finding.evidence["role"] == "spender"
        for finding in report.findings
    )


def test_missing_intel_degrades_without_losing_the_report():
    report = analyze(
        facts(
            calls=[{"target": VERIFIED, "function": "swap", "args": {}}],
            contracts={VERIFIED: {"address": VERIFIED, "verified": True}},
            simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 1000.0},
            intel_loaded=False,
        )
    )
    assert report.verdict.level == "unknown"
    assert report.meta.missing == ["address_intel"]
    assert "无法评估" in report.verdict.summary


def test_sanctioned_address_is_reported_by_its_own_rule():
    report = analyze(
        facts(
            to=SPENDER,
            calls=[],
            simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 100.0},
            address_flags={SPENDER: "OFAC 制裁名单"},
            address_flag_sources={SPENDER: "ofac-sanctions"},
        )
    )
    assert report.verdict.level == "critical"
    ids = [finding.rule_id for finding in report.findings]
    assert "sanctioned-address" in ids
    assert "dangerous-counterparty" not in ids  # 同一个地址不重复报两条
    finding = next(f for f in report.findings if f.rule_id == "sanctioned-address")
    assert finding.evidence["list"] == "ofac-sanctions"
    assert finding.evidence["address"] == SPENDER


def test_unlimited_approval_to_eoa_spender_is_high():
    report = analyze(
        facts(
            calls=[approve()],
            contracts={
                TOKEN: {"address": TOKEN, "verified": True},
                SPENDER: {"address": SPENDER, "is_contract": False},
            },
            simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 100.0},
        )
    )
    assert report.verdict.level == "high"
    finding = next(f for f in report.findings if f.rule_id == "unlimited-approval-eoa")
    assert finding.evidence["spender"] == SPENDER
    assert finding.evidence["amount"] == "unlimited"


def test_approve_on_non_contract_token_is_ignored():
    report = analyze(
        facts(
            calls=[approve()],
            contracts={
                TOKEN: {"address": TOKEN, "is_contract": False},
                SPENDER: {"address": SPENDER, "is_contract": False},
            },
            simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 100.0},
        )
    )
    assert report.findings == []
    assert report.verdict.level == "info"


def test_phishing_origin_is_critical():
    report = analyze(
        facts(
            calls=[{"target": VERIFIED, "function": "swap", "args": {}}],
            contracts={VERIFIED: {"address": VERIFIED, "verified": True}},
            simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 100.0},
            origin="https://claim-paws.community/claim",
            origin_domain="claim-paws.community",
            origin_flagged=True,
            origin_reason="ScamSniffer 钓鱼域名库",
            origin_source="scamsniffer-domains",
        )
    )
    assert report.verdict.level == "critical"
    finding = report.findings[0]
    assert finding.rule_id == "phishing-origin"
    assert finding.evidence["domain"] == "claim-paws.community"
    assert report.origin is not None and report.origin.flagged is True


def test_origin_without_domain_intel_degrades():
    report = analyze(
        facts(
            calls=[{"target": VERIFIED, "function": "swap", "args": {}}],
            contracts={VERIFIED: {"address": VERIFIED, "verified": True}},
            simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 100.0},
            origin="https://example.com",
            origin_domain="example.com",
            origin_intel_loaded=False,
        )
    )
    assert report.verdict.level == "unknown"
    assert report.meta.missing == ["domain_intel"]


def test_clean_origin_does_not_add_findings():
    report = analyze(
        facts(
            calls=[{"target": VERIFIED, "function": "swap", "args": {}}],
            contracts={VERIFIED: {"address": VERIFIED, "verified": True}},
            simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 100.0},
            origin="https://app.uniswap.org",
            origin_domain="app.uniswap.org",
            origin_flagged=False,
            origin_intel_loaded=True,
        )
    )
    assert report.findings == []
    assert report.verdict.level == "info"
    assert report.origin is not None and report.origin.flagged is False


def test_risky_token_honeypot_is_high():
    report = analyze(
        facts(
            contracts={TOKEN: {"address": TOKEN, "name": "Inuko", "verified": True}},
            simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 100.0},
            token_flags={TOKEN: ["is_honeypot", "hidden_owner"]},
        )
    )
    assert report.verdict.level == "high"
    finding = report.findings[0]
    assert finding.rule_id == "risky-token"
    assert "蜜罐:买入后无法卖出" in finding.evidence["reasons"]


def test_risky_token_mintable_is_medium():
    report = analyze(
        facts(
            contracts={TOKEN: {"address": TOKEN, "verified": True}},
            simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 100.0},
            token_flags={TOKEN: ["mintable"]},
        )
    )
    assert report.verdict.level == "medium"
    assert report.findings[0].rule_id == "risky-token"


def test_origin_remote_check_failure_degrades():
    report = analyze(
        facts(
            calls=[{"target": TOKEN, "function": "swap", "args": {}}],
            contracts={TOKEN: {"address": TOKEN, "verified": True}},
            simulation={"succeeded": True, "asset_changes": [], "portfolio_value_usd": 100.0},
            origin="https://new-phish.example",
            origin_domain="new-phish.example",
            origin_flagged=False,
            origin_intel_loaded=True,
            intel_missing=["goplus_phishing"],
        )
    )
    assert report.verdict.level == "unknown"
    assert report.meta.missing == ["goplus_phishing"]
