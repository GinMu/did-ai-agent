"""取证结果(事实)的数据模型:规则引擎只吃这个,不关心数据从哪来。

这样安排的好处:先写规则与测试,fixture 和真实 RPC 都只是"填 facts"的适配器;
以后换 RPC/模拟供应商,规则层一行不用改。
"""

from __future__ import annotations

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


class TxFacts(BaseModel):
    """一笔交易的只读取证结果。"""

    model_config = ConfigDict(extra="forbid")

    tx_hash: str
    chain_id: int
    status: Literal["success", "failed"] = "success"
    sender: str
    to: str | None = None
    value_wei: str = "0"
    calls: list[DecodedCall] = Field(default_factory=list)
    # 地址 → 元数据;地址统一小写
    contracts: dict[str, ContractInfo] = Field(default_factory=dict)
    simulation: SimulationReport | None = None
    # 取证工具版本,原样进报告的 meta.tool_versions
    tool_versions: dict[str, str] = Field(default_factory=dict)
