"""P0 规则引擎:纯函数,输入 `TxFacts`,输出 findings 与"缺了哪些数据"。

为什么规则不交给模型:分级必须可复现。同一笔交易今天判 High、明天判 Medium,
产品就没法用。模型只负责把这堆结构化结论讲成人话。

规则清单版本化(`RULES_VERSION`):改阈值、加规则都要升版本,报告里能追溯。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .facts import (
    MAX_UINT160,
    MAX_UINT256,
    PERMIT2_ADDRESS,
    ApprovalFact,
    OperatorApproval,
    TxFacts,
    approval_amount,
    approval_spender,
    counterparties,
)
from .schema import Finding, Severity

RULES_VERSION = "1.7.0"

# 制裁名单来源:命中这些来源的地址交给专门的规则
SANCTION_SOURCES = frozenset({"ofac-sanctions", "chainalysis-sanctions"})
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
        return value in {MAX_UINT256, MAX_UINT160}
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"unlimited", "infinite", "max"}:
            return True
        try:
            return int(text, 0) in {MAX_UINT256, MAX_UINT160}
        except ValueError:
            return False
    return False


def _phishing_origin(facts: TxFacts) -> RuleResult:
    """交易由已知钓鱼网站发起:页面本身就是攻击面,优先级最高。"""
    if not facts.origin:
        return RuleResult()
    if not facts.origin_flagged:
        if not facts.origin_intel_loaded:
            return RuleResult(missing=["domain_intel"])
        if "goplus_phishing" in facts.intel_missing:
            return RuleResult(missing=["goplus_phishing"])
        return RuleResult()
    return RuleResult(
        findings=[
            Finding(
                rule_id="phishing-origin",
                severity=Severity.CRITICAL,
                title="交易由已知钓鱼网站发起",
                evidence={
                    "origin": facts.origin,
                    "domain": facts.origin_domain,
                    "reason": facts.origin_reason,
                    "list": facts.origin_source,
                },
                source="intel:domains",
                remediation="关闭该页面,不要在钱包里确认;如果已经签名,尽快撤销相关授权",
            )
        ]
    )


def _sanctioned_address(facts: TxFacts) -> RuleResult:
    """命中制裁名单:合规风险,单独一条规则(证据里能说清是哪个名单)。"""
    missing = list(facts.intel_missing)
    if not facts.intel_loaded and "address_intel" not in missing:
        missing.append("address_intel")
    findings: list[Finding] = []
    for address, role in counterparties(facts):
        source = facts.address_flag_sources.get(address)
        if source not in SANCTION_SOURCES:
            continue
        findings.append(
            Finding(
                rule_id="sanctioned-address",
                severity=Severity.CRITICAL,
                title="与制裁名单地址交互",
                evidence={
                    "address": address,
                    "role": role,
                    "list": source,
                    "reason": facts.address_flags.get(address),
                },
                source="intel:sanctions",
                remediation="停止操作;涉及制裁名单的交易可能有合规后果,必要时联系合规/法务",
            )
        )
    return RuleResult(findings, missing)


def _dangerous_counterparty(facts: TxFacts) -> RuleResult:
    """对手方命中危险地址库:交易对手方本身有问题,优先级最高。"""
    missing = list(facts.intel_missing)
    if not facts.intel_loaded and "address_intel" not in missing:
        missing.append("address_intel")
    findings: list[Finding] = []
    for address, role in counterparties(facts):
        if facts.address_flag_sources.get(address) in SANCTION_SOURCES:
            continue  # 制裁由 _sanctioned_address 单独报,避免重复
        reason = facts.address_flags.get(address)
        if not reason:
            continue
        findings.append(
            Finding(
                rule_id="dangerous-counterparty",
                severity=Severity.CRITICAL,
                title="与已知危险地址交互",
                evidence={
                    "address": address,
                    "role": role,
                    "reason": reason,
                    "label": facts.address_labels.get(address),
                },
                source="intel",
                remediation="立即停止操作;若已经授权,尽快在钱包里撤销该授权",
            )
        )
    return RuleResult(findings, missing)


def _approvals_from_calls(facts: TxFacts) -> list[ApprovalFact]:
    """兼容只带 calldata 的 facts(测试/旧 fixture):从调用里还原授权。"""
    approvals: list[ApprovalFact] = []
    for call in facts.calls:
        if (call.function or "").lower() not in _APPROVAL_FUNCTIONS:
            continue
        amount = approval_amount(call.args)
        spender = approval_spender(call.args)
        if amount is None or spender is None:
            continue
        token = call.target
        if token.lower() == PERMIT2_ADDRESS:
            token = str(call.args.get("token") or "")
            if not token:
                continue
        approvals.append(
            ApprovalFact(
                token=token,
                owner=facts.sender,
                spender=str(spender),
                amount=str(amount),
                source="calldata",
            )
        )
    return approvals


def _operator_list(facts: TxFacts) -> list[OperatorApproval]:
    seen: set[tuple[str, str]] = set()
    unique: list[OperatorApproval] = []
    for approval in facts.operator_approvals:
        key = (approval.token.lower(), approval.operator.lower())
        if key in seen:
            continue
        seen.add(key)
        unique.append(approval)
    return unique


def _approval_list(facts: TxFacts) -> list[ApprovalFact]:
    """优先用取证层给的授权(receipt 日志更全),去重后返回。"""
    approvals = list(facts.approvals) or _approvals_from_calls(facts)
    seen: set[tuple[str, str, str]] = set()
    unique: list[ApprovalFact] = []
    for approval in approvals:
        key = (approval.token.lower(), approval.spender.lower(), approval.amount)
        if key in seen:
            continue
        seen.add(key)
        unique.append(approval)
    return unique


# GoPlus 代币安全字段 → (等级, 人话)
TOKEN_FLAG_LEVELS: dict[str, tuple[Severity, str]] = {
    "is_honeypot": (Severity.HIGH, "蜜罐:买入后无法卖出"),
    "cannot_sell_all": (Severity.HIGH, "无法全部卖出"),
    "cannot_buy": (Severity.HIGH, "无法买入"),
    "owner_change_balance": (Severity.HIGH, "owner 可修改余额"),
    "hidden_owner": (Severity.HIGH, "隐藏 owner"),
    "selfdestruct": (Severity.HIGH, "合约可自毁"),
    "is_airdrop_scam": (Severity.HIGH, "空投诈骗"),
    "is_blacklisted": (Severity.HIGH, "黑名单代币,无法转账"),
    "extreme_tax": (Severity.HIGH, "买卖税超过 50%"),
    "mintable": (Severity.MEDIUM, "可增发"),
    "transfer_pausable": (Severity.MEDIUM, "可暂停转账"),
    "trading_cooldown": (Severity.MEDIUM, "交易冷却"),
    "personal_slippage_modifiable": (Severity.MEDIUM, "可改个人滑点"),
    "slippage_modifiable": (Severity.MEDIUM, "可改滑点/税率"),
    "external_call": (Severity.MEDIUM, "外部调用风险"),
    "high_tax": (Severity.MEDIUM, "买卖税超过 10%"),
    "closed_source": (Severity.MEDIUM, "合约未开源"),
}


def _risky_token(facts: TxFacts) -> RuleResult:
    """代币本身的安全属性(GoPlus token security):蜜罐、可改余额、可增发……"""
    findings: list[Finding] = []
    for token, flags in facts.token_flags.items():
        known = [
            (TOKEN_FLAG_LEVELS[flag][0], TOKEN_FLAG_LEVELS[flag][1])
            for flag in flags
            if flag in TOKEN_FLAG_LEVELS
        ]
        if not known:
            continue
        severity = (
            Severity.HIGH if any(level is Severity.HIGH for level, _ in known) else Severity.MEDIUM
        )
        reasons = [reason for _, reason in known]
        findings.append(
            Finding(
                rule_id="risky-token",
                severity=severity,
                title="代币存在蜜罐/高危权限" if severity is Severity.HIGH else "代币权限可被修改",
                evidence={
                    "token": token,
                    "name": (facts.contracts.get(token).name if token in facts.contracts else None),
                    "reasons": reasons,
                    "list": "goplus-token",
                },
                source="intel:goplus",
                remediation="不要买入或授权该代币;已持有的尽快换成主流资产",
            )
        )
    return RuleResult(findings=findings)


def _unlimited_approval(facts: TxFacts) -> RuleResult:
    """无限授权看的是 **spender**,不是 token。

    真实钓鱼是"USDC 无限授权给一个未验证/普通地址的 spender";token 本身往往是已验证的。
    所以这里按 spender 分三种:普通地址 → High;未验证合约 → High;已验证合约 → 不报。
    """
    findings: list[Finding] = []
    missing: list[str] = []
    for approval in _approval_list(facts):
        if approval.source == "permit":
            continue  # permit 有单独规则,避免重复报
        if not _is_unlimited(approval.amount):
            continue

        token = facts.contracts.get(approval.token.lower())
        if token is not None and token.is_contract is False:
            continue  # token 本身不是合约,approve 不可能生效

        spender = facts.contracts.get(approval.spender.lower())
        if spender is None or spender.verified is None:
            if spender is not None and spender.is_contract is False:
                findings.append(
                    Finding(
                        rule_id="unlimited-approval-eoa",
                        severity=Severity.HIGH,
                        title="向普通地址授予无限额度",
                        evidence={
                            "token": approval.token,
                            "tokenName": token.name if token else None,
                            "spender": approval.spender,
                            "amount": "unlimited",
                            "source": approval.source,
                            "currentAllowance": approval.current_allowance,
                        },
                        source="calldata/logs+code",
                        remediation="把额度改为本次实际用量;普通地址不需要无限授权",
                    )
                )
            else:
                missing.append("contract_verification")
            continue
        if spender.verified:
            continue
        findings.append(
            Finding(
                rule_id="unlimited-approval-unverified",
                severity=Severity.HIGH,
                title="向未验证合约授予无限额度",
                evidence={
                    "token": approval.token,
                    "tokenName": token.name if token else None,
                    "spender": approval.spender,
                    "verified": False,
                    "amount": "unlimited",
                    "source": approval.source,
                    "currentAllowance": approval.current_allowance,
                },
                source="calldata/logs+metadata",
                remediation="把额度改为本次实际用量;或在钱包里撤销该授权",
            )
        )
    return RuleResult(findings, missing)


def _unlimited_permit(facts: TxFacts) -> RuleResult:
    findings: list[Finding] = []
    for approval in _approval_list(facts):
        if approval.source != "permit" or not _is_unlimited(approval.amount):
            continue
        findings.append(
            Finding(
                rule_id="unlimited-permit",
                severity=Severity.HIGH,
                title="签署了无限额度的 permit 授权",
                evidence={
                    "token": approval.token,
                    "spender": approval.spender,
                    "amount": "unlimited",
                    "currentAllowance": approval.current_allowance,
                },
                source="calldata",
                remediation="改成只授权本次需要的数量;已签名无法撤销,只能再发一笔授权覆盖",
            )
        )
    return RuleResult(findings)


def _operator_approval(facts: TxFacts) -> RuleResult:
    findings: list[Finding] = []
    missing: list[str] = []
    for approval in _operator_list(facts):
        if not approval.approved:
            continue
        if approval.operator_is_contract is None:
            missing.append("operator_code")
            continue
        if approval.operator_is_contract:
            continue  # 授权给市场合约很常见,先不报
        findings.append(
            Finding(
                rule_id="operator-approval-eoa",
                severity=Severity.HIGH,
                title="把全部 NFT 授权给了普通地址",
                evidence={
                    "token": approval.token,
                    "operator": approval.operator,
                    "source": approval.source,
                },
                source="calldata/logs",
                remediation="取消该 operator 授权(setApprovalForAll(false)),只授权给可信市场合约",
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
    Rule(id="phishing-origin", run=_phishing_origin),
    Rule(id="risky-token", run=_risky_token),
    Rule(id="sanctioned-address", run=_sanctioned_address),
    Rule(id="dangerous-counterparty", run=_dangerous_counterparty),
    Rule(id="unlimited-approval-unverified", run=_unlimited_approval),
    Rule(id="unlimited-permit", run=_unlimited_permit),
    Rule(id="operator-approval-eoa", run=_operator_approval),
    Rule(id="unverified-contract", run=_unverified_contract),
    Rule(id="asset-net-outflow", run=_net_outflow),
)
