"""给模型看的风险报告视图:字段白名单 + 长度上限(W7 的结果信封配套)。

报告里有些字段来自外部(合约名、GoPlus 原因、域名),原样塞进 prompt 就是注入面。
这里只保留叙述需要的字段,并对字符串做控制字符清理与截断。
"""

from __future__ import annotations

import re
from itertools import islice
from typing import Any

from .schema import RiskReport

MAX_TEXT = 160
MAX_FINDINGS = 8
MAX_LABELS = 10
MAX_ASSET_CHANGES = 5

# 证据里允许出现的键;其余(原始 calldata、大数组等)不喂给模型
EVIDENCE_KEYS = frozenset(
    {
        "address",
        "role",
        "token",
        "tokenName",
        "spender",
        "operator",
        "verified",
        "amount",
        "source",
        "currentAllowance",
        "list",
        "reason",
        "reasons",
        "label",
        "origin",
        "domain",
        "ratio",
        "outflowUsd",
        "portfolioUsd",
        "contract",
        "name",
    }
)

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        text = _CONTROL.sub("", value).strip()
        return text[:MAX_TEXT] + "…" if len(text) > MAX_TEXT else text
    if isinstance(value, dict):
        return {str(key)[:40]: _clean(item) for key, item in list(value.items())[:20]}
    if isinstance(value, list):
        return [_clean(item) for item in value[:10]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _CONTROL.sub("", str(value))[:MAX_TEXT]


def report_for_model(report: RiskReport) -> dict[str, Any]:
    """紧凑、有界、可叙述的报告;不包含原始 calldata 与未列入白名单的证据。"""
    findings = []
    for finding in report.findings[:MAX_FINDINGS]:
        evidence = {
            key: _clean(value) for key, value in finding.evidence.items() if key in EVIDENCE_KEYS
        }
        findings.append(
            {
                "rule_id": finding.rule_id,
                "severity": finding.severity.value,
                "title": _clean(finding.title),
                "remediation": _clean(finding.remediation),
                "evidence": evidence,
            }
        )

    simulation = None
    if report.simulation is not None:
        simulation = {
            "succeeded": report.simulation.succeeded,
            "asset_changes": [
                {
                    "symbol": _clean(change.symbol),
                    "delta": _clean(change.delta),
                    "usd_value": change.usd_value,
                }
                for change in report.simulation.asset_changes[:MAX_ASSET_CHANGES]
            ],
        }

    origin = None
    if report.origin is not None:
        origin = {
            "url": _clean(report.origin.url),
            "domain": _clean(report.origin.domain),
            "flagged": report.origin.flagged,
            "source": _clean(report.origin.source),
            "reason": _clean(report.origin.reason),
        }

    return {
        "tx_hash": report.tx_hash,
        "chain_id": report.chain_id,
        "verdict": {
            "level": report.verdict.level.value,
            "score": report.verdict.score,
            "summary": _clean(report.verdict.summary),
        },
        "findings": findings,
        "simulation": simulation,
        "origin": origin,
        "labels": {
            _clean(address): _clean(name)
            for address, name in islice(report.labels.items(), MAX_LABELS)
        },
        "missing": list(report.meta.missing),
        "rules_version": report.meta.rules_version,
    }
