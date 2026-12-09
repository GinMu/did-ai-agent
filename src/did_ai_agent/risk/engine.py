"""把规则结果聚合成一份报告:定级、排序、生成一句话结论。

聚合规则(刻意保守):

- 结论等级 = 最严重的那条 finding,不"平均";
- 分数 = 最高分 + 每条额外发现 +5(封顶 100),只用于排序,不是概率;
- **没有发现但缺数据 → `unknown`**,绝不因为"没查到"就说"低风险";
- 交易执行失败 → `info`:链上状态没变,不构成资金损失。
"""

from __future__ import annotations

from datetime import UTC, datetime

from .facts import TxFacts
from .rules import RULES, RULES_VERSION
from .schema import (
    SEVERITY_RANK,
    SEVERITY_SCORE,
    Finding,
    OriginReport,
    ReportMeta,
    RiskReport,
    Verdict,
    VerdictLevel,
)

# 缺数据时的用户可读名称
MISSING_LABELS = {
    "simulation": "交易模拟",
    "contract_verification": "合约验证状态",
    "portfolio_value": "资产总额",
    "asset_prices": "资产价格",
    "address_intel": "地址情报",
    "goplus": "GoPlus 情报",
    "operator_code": "operator 地址类型",
}


def _summary(findings: list[Finding]) -> str:
    if not findings:
        return ""
    top = findings[0]
    if len(findings) == 1:
        return top.title
    return f"{top.title}(共 {len(findings)} 项发现)"


def _origin(facts: TxFacts) -> OriginReport | None:
    if not facts.origin or not facts.origin_domain:
        return None
    return OriginReport(
        url=facts.origin,
        domain=facts.origin_domain,
        flagged=facts.origin_flagged,
        source=facts.origin_source,
        reason=facts.origin_reason,
    )


def analyze(facts: TxFacts, *, evaluated_at: datetime | None = None) -> RiskReport:
    """纯函数:同样的 facts + 同样的时间 → 同样的报告(便于回归与缓存)。"""
    moment = evaluated_at or datetime.now(UTC)
    meta = ReportMeta(
        rules_version=RULES_VERSION,
        tool_versions=dict(facts.tool_versions),
        evaluated_at=moment.isoformat(timespec="seconds"),
        missing=[],
    )

    if facts.status == "failed":
        meta.missing = []
        return RiskReport(
            tx_hash=facts.tx_hash,
            chain_id=facts.chain_id,
            verdict=Verdict(
                level=VerdictLevel.INFO, score=0, summary="交易执行失败,链上状态未改变"
            ),
            findings=[],
            simulation=facts.simulation,
            meta=meta,
        )

    findings: list[Finding] = []
    missing: set[str] = set()
    for rule in RULES:
        result = rule.run(facts)
        findings.extend(result.findings)
        missing.update(result.missing)

    findings.sort(key=lambda finding: (-SEVERITY_RANK[finding.severity], finding.rule_id))
    meta.missing = sorted(missing)

    if findings:
        top = findings[0]
        score = min(100, SEVERITY_SCORE[top.severity] + 5 * (len(findings) - 1))
        verdict = Verdict(
            level=VerdictLevel(top.severity.value),
            score=score,
            summary=_summary(findings),
        )
    elif missing:
        labels = [MISSING_LABELS.get(key, key) for key in sorted(missing)]
        verdict = Verdict(
            level=VerdictLevel.UNKNOWN,
            score=0,
            summary="暂时无法评估(缺少" + "、".join(labels) + "),请勿据此认为安全",
        )
    else:
        verdict = Verdict(level=VerdictLevel.INFO, score=0, summary="未发现已知风险")

    return RiskReport(
        tx_hash=facts.tx_hash,
        chain_id=facts.chain_id,
        verdict=verdict,
        findings=findings,
        simulation=facts.simulation,
        origin=_origin(facts),
        labels=dict(facts.address_labels),
        meta=meta,
    )
