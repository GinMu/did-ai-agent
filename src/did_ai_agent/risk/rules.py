"""P0 规则引擎:纯函数,输入 `TxFacts`,输出 findings 与"缺了哪些数据"。

为什么规则不交给模型:分级必须可复现。同一笔交易今天判 High、明天判 Medium,
产品就没法用。模型只负责把这堆结构化结论讲成人话。

规则清单版本化(`RULES_VERSION`):改阈值、加规则都要升版本,报告里能追溯。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .facts import TxFacts
from .schema import Finding, Severity

RULES_VERSION = "1.0.0"

# uint256 上限:approve 常见写法是 2**256-1
MAX_UINT256 = 2**256 - 1
# 资产净流出超过这个比例判 High(业务文档第 6 节)
OUTFLOW_HIGH_RATIO = 0.8
# 视为"无限授权"的函数
_APPROVAL_FUNCTIONS = {"approve", "increaseallowance"}


@dataclass(frozen=True)
class RuleResult:
    findings: list[Finding] = field(default_factory=list)
    # 规则需要但没拿到的数据类别(进 meta.missing)
    missing: list[str] = field(default_factory=list)


def _is_unlimited(value: Any) -> bool:
    """额度是不是"无限":支持 uint256 上限、十六进制与语义化写法。"""
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, int):
        return value == MAX_UINT256
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"unlimited", "infinite", "max"}:
            return True
        try:
            return int(text, 0) == MAX_UINT256
        except ValueError:
            return False
    return False


def _approval_amount(args: dict[str, Any]) -> Any:
    for key in ("amount", "value", "allowance"):
        if key in args:
            return args[key]
    return None


def _unlimited_approval(facts: TxFacts) -> RuleResult:
    findings: list[Finding] = []
    missing: list[str] = []
    for call in facts.calls:
        if (call.function or "").lower() not in _APPROVAL_FUNCTIONS:
            continue
        amount = _approval_amount(call.args)
        if not _is_unlimited(amount):
            continue
        contract = facts.contracts.get(call.target.lower())
        if contract is not None and contract.is_contract is False:
            continue  # 目标是普通地址:没有"合约验证"这回事
        if contract is None or contract.verified is None:
            missing.append("contract_verification")
            continue
        if contract.verified:
            continue
        findings.append(
            Finding(
                rule_id="unlimited-approval-unverified",
                severity=Severity.HIGH,
                title="向未验证合约授予无限额度",
                evidence={
                    "token": contract.address,
                    "tokenName": contract.name,
                    "verified": contract.verified,
                    "spender": call.args.get("spender"),
                    "amount": "unlimited",
                    "function": call.function,
                    "selector": call.selector,
                },
                source="calldata+metadata",
                remediation="把额度改为本次实际用量;或在钱包里撤销该授权",
            )
        )
    return RuleResult(findings, missing)


def _unverified_contract(facts: TxFacts) -> RuleResult:
    findings: list[Finding] = []
    missing: list[str] = []
    seen: set[str] = set()
    for call in facts.calls:
        target = call.target.lower()
        contract = facts.contracts.get(target)
        if contract is not None and contract.is_contract is False:
            continue
        if contract is None or contract.verified is None:
            missing.append("contract_verification")
            continue
        if contract.verified or target in seen:
            continue
        seen.add(target)
        findings.append(
            Finding(
                rule_id="unverified-contract",
                severity=Severity.MEDIUM,
                title="与未验证合约交互",
                evidence={
                    "contract": contract.address,
                    "name": contract.name,
                    "verified": False,
                    "function": call.function,
                },
                source="metadata",
                remediation="在区块浏览器确认合约源码与创建者后再交互",
            )
        )
    return RuleResult(findings, missing)


def _net_outflow(facts: TxFacts) -> RuleResult:
    simulation = facts.simulation
    if simulation is None:
        return RuleResult(missing=["simulation"])
    if not simulation.succeeded:
        return RuleResult(missing=["simulation"])
    total = simulation.portfolio_value_usd
    if total is None or total <= 0:
        return RuleResult(missing=["portfolio_value"])
    if any(change.usd_value is None for change in simulation.asset_changes):
        return RuleResult(missing=["asset_prices"])

    outflow = -sum(
        min(change.usd_value, 0.0)  # type: ignore[arg-type]
        for change in simulation.asset_changes
    )
    ratio = outflow / total
    if ratio <= OUTFLOW_HIGH_RATIO:
        return RuleResult()
    return RuleResult(
        findings=[
            Finding(
                rule_id="asset-net-outflow",
                severity=Severity.HIGH,
                title="模拟显示资产净流出过高",
                evidence={
                    "ratio": round(ratio, 4),
                    "outflowUsd": round(outflow, 2),
                    "portfolioUsd": round(total, 2),
                    "assetChanges": [change.model_dump() for change in simulation.asset_changes],
                },
                source="simulation",
                remediation="核对收款地址与授权范围;不确认来源时不要签名",
            )
        ]
    )


@dataclass(frozen=True)
class Rule:
    id: str
    run: Callable[[TxFacts], RuleResult]


# 顺序固定:报告里的 findings 排序与之一致,保证可复现
RULES: tuple[Rule, ...] = (
    Rule(id="unlimited-approval-unverified", run=_unlimited_approval),
    Rule(id="unverified-contract", run=_unverified_contract),
    Rule(id="asset-net-outflow", run=_net_outflow),
)
