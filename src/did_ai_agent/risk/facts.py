"""取证结果(事实)的数据模型:规则引擎只吃这个,不关心数据从哪来。

这样安排的好处:先写规则与测试,fixture 和真实 RPC 都只是"填 facts"的适配器;
以后换 RPC/模拟供应商,规则层一行不用改。
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .schema import SimulationReport


class ContractInfo(BaseModel):
    """调用目标的元数据;`verified=None` 表示"没查到",不是"未验证"。"""

    model_config = ConfigDict(extra="forbid")

    address: str
    name: str | None = None
    # None = 没查;False = 普通地址(EOA);True = 有代码的合约
    is_contract: bool | None = None
    verified: bool | None = None
    is_proxy: bool | None = None
    implementation: str | None = None


class DecodedCall(BaseModel):
    """calldata 解码后的一次调用(代理调用已展开到实现时,由取证层负责)。"""

    model_config = ConfigDict(extra="forbid")

    target: str
    selector: str | None = None
    function: str | None = None
    args: dict[str, Any] = Field(default_factory=dict)


class ApprovalFact(BaseModel):
    """一次授权:来自 calldata 或 receipt 里的 Approval 日志。

    `current_allowance` 是链上 `allowance(owner, spender)` 的当前值(查不到就是 None),
    用来区分"交易里授了无限额度"和"现在额度确实还是无限"。
    """

    model_config = ConfigDict(extra="forbid")

    token: str
    owner: str
    spender: str
    amount: str
    source: Literal["calldata", "log", "permit", "permit2"] = "calldata"
    current_allowance: str | None = None


class OperatorApproval(BaseModel):
    """ERC-721/1155 的 setApprovalForAll:把「全部 NFT」交给一个 operator。"""

    model_config = ConfigDict(extra="forbid")

    token: str
    owner: str
    operator: str
    approved: bool
    source: Literal["calldata", "log"] = "calldata"
    # None = 没查到;False = 普通地址(EOA),这是真正危险的情况
    operator_is_contract: bool | None = None


class TxFacts(BaseModel):
    """一笔交易的只读取证结果。"""

    model_config = ConfigDict(extra="forbid")

    # unsignedTx 没有 hash
    tx_hash: str | None = None
    chain_id: int
    status: Literal["success", "failed", "unsigned"] = "success"
    sender: str
    to: str | None = None
    value_wei: str = "0"
    calls: list[DecodedCall] = Field(default_factory=list)
    approvals: list[ApprovalFact] = Field(default_factory=list)
    operator_approvals: list[OperatorApproval] = Field(default_factory=list)
    # 地址 → 元数据;地址统一小写
    contracts: dict[str, ContractInfo] = Field(default_factory=dict)
    simulation: SimulationReport | None = None
    # 取证工具版本,原样进报告的 meta.tool_versions
    tool_versions: dict[str, str] = Field(default_factory=dict)

    # 地址情报(由 IntelStore 在 analyze 之前填充)
    # 地址 → 命中原因(危险地址)
    address_flags: dict[str, str] = Field(default_factory=dict)
    # 地址 → 命中来源(ofac-sanctions / chainalysis-sanctions / goplus …),决定用哪条规则
    address_flag_sources: dict[str, str] = Field(default_factory=dict)
    # 地址 → 人类可读标签(CEX/协议/代币名)
    address_labels: dict[str, str] = Field(default_factory=dict)
    # False 表示本地情报库不可用:此时"没命中"不能当作"安全",规则会降级
    intel_loaded: bool = True
    # 哪些情报来源这次没查成(本地库/GoPlus…),进报告的 meta.missing
    intel_missing: list[str] = Field(default_factory=list)

    # 代币安全(GoPlus token security):token → 命中的 flag key
    token_flags: dict[str, list[str]] = Field(default_factory=dict)

    # 交易来源(dApp URL/域名)与钓鱼域名库的判定
    origin: str | None = None
    origin_domain: str | None = None
    origin_flagged: bool = False
    origin_reason: str | None = None
    origin_source: str | None = None
    origin_intel_loaded: bool = True


_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")

MAX_UINT256 = 2**256 - 1
MAX_UINT160 = 2**160 - 1
# Uniswap Permit2,所有 EVM 链同一地址
PERMIT2_ADDRESS = "0x000000000022d473030f116ddee9f6b43ac78ba3"


def _first_arg(args: dict[str, Any], names: tuple[str, ...]) -> Any:
    for name in names:
        if name in args:
            return args[name]
    return None


def approval_spender(args: dict[str, Any]) -> Any:
    """授权对象;不同 ABI 的参数名不统一(_spender / spender / operator)。"""
    return _first_arg(args, ("spender", "_spender", "operator", "_operator"))


def approval_amount(args: dict[str, Any]) -> Any:
    """授权额度;不同 ABI 的参数名不统一(_value / value / amount / wad)。"""
    return _first_arg(
        args, ("amount", "_amount", "value", "_value", "addedValue", "wad", "allowance")
    )


def counterparties(facts: TxFacts) -> list[tuple[str, str]]:
    """交易涉及哪些地址、各自是什么角色(to / target / spender / recipient / operator)。

    去重后保持首次出现的顺序,规则与情报查询共用同一份定义。
    """
    pairs: list[tuple[str, str]] = []
    if facts.to:
        pairs.append((facts.to.lower(), "to"))
    for call in facts.calls:
        pairs.append((call.target.lower(), "target"))
        for key, role in (
            ("spender", "spender"),
            ("to", "recipient"),
            ("operator", "operator"),
        ):
            value = call.args.get(key)
            if isinstance(value, str) and _ADDRESS.match(value):
                pairs.append((value.lower(), role))
    seen: set[str] = set()
    unique: list[tuple[str, str]] = []
    for address, role in pairs:
        if address not in seen:
            seen.add(address)
            unique.append((address, role))
    return unique


def token_addresses(facts: TxFacts) -> list[str]:
    """可能被当作代币查询的地址:to、调用目标、授权/operator 里的 token。"""
    tokens: list[str] = []
    for address in (
        facts.to,
        *(call.target for call in facts.calls),
        *(approval.token for approval in facts.approvals),
        *(item.token for item in facts.operator_approvals),
    ):
        if address:
            lowered = address.lower()
            if lowered not in tokens:
                tokens.append(lowered)
    return tokens
