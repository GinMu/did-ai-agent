"""B 线(交易风险)的对外契约:报告、发现、证据、模拟。

设计约束来自 `docs/business/eth-transaction-risk-agent.md`:

- **证据可核验**:每条 finding 都带 `evidence` 与 `source`,用户能自己复核;
- **可追溯**:`meta.rules_version` / `tool_versions` / `evaluated_at` 必须回传,
  因为同一笔交易在不同规则版本下结论可能不同;
- **降级不撒谎**:数据缺失时 verdict 是 `unknown`,绝不默认 `low`。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


class Severity(StrEnum):
    """单条发现的等级。"""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class VerdictLevel(StrEnum):
    """整笔交易的结论;比 Severity 多一个 `unknown`(数据不足)。"""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"
    UNKNOWN = "unknown"


SEVERITY_RANK: dict[Severity, int] = {
    Severity.INFO: 0,
    Severity.LOW: 1,
    Severity.MEDIUM: 2,
    Severity.HIGH: 3,
    Severity.CRITICAL: 4,
}

SEVERITY_SCORE: dict[Severity, int] = {
    Severity.INFO: 0,
    Severity.LOW: 25,
    Severity.MEDIUM: 50,
    Severity.HIGH: 75,
    Severity.CRITICAL: 90,
}


class Finding(BaseModel):
    """一条规则命中的结果;`evidence` 里的字段就是用户复核的依据。"""

    model_config = ConfigDict(extra="forbid")

    rule_id: str
    severity: Severity
    title: str
    evidence: dict[str, Any] = Field(default_factory=dict)
    source: str
    remediation: str


class AssetChange(BaseModel):
    """模拟后的资产变化;金额用十进制字符串,避免浮点误差。"""

    model_config = ConfigDict(extra="forbid")

    symbol: str
    address: str | None = None
    delta: str
    usd_value: float | None = None


class SimulationReport(BaseModel):
    """交易模拟结果。缺失或缺价格时,依赖它的规则要显式降级。"""

    model_config = ConfigDict(extra="forbid")

    succeeded: bool = True
    asset_changes: list[AssetChange] = Field(default_factory=list)
    portfolio_value_usd: float | None = None
    notes: list[str] = Field(default_factory=list)


class Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: VerdictLevel
    score: int = Field(ge=0, le=100)
    summary: str


class ReportMeta(BaseModel):
    """可追溯性:同一笔交易在不同版本下的结论必须能解释。"""

    model_config = ConfigDict(extra="forbid")

    rules_version: str
    tool_versions: dict[str, str] = Field(default_factory=dict)
    evaluated_at: str
    # 哪些数据没拿到,导致对应规则没跑(降级要显式)
    missing: list[str] = Field(default_factory=list)


class OriginReport(BaseModel):
    """交易来源的判定结果;没传 origin 时为 None。"""

    model_config = ConfigDict(extra="forbid")

    url: str
    domain: str
    flagged: bool
    source: str | None = None
    reason: str | None = None


class RiskReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 已上链交易有 hash;unsignedTx 没有
    tx_hash: str | None = None
    chain_id: int
    verdict: Verdict
    findings: list[Finding] = Field(default_factory=list)
    simulation: SimulationReport | None = None
    # 交易来源(钱包传入的 dApp URL/域名)的判定
    origin: OriginReport | None = None
    # 交易涉及地址的人类可读标签(来自 eth-labels 等情报)
    labels: dict[str, str] = Field(default_factory=dict)
    meta: ReportMeta


class UnsignedTx(BaseModel):
    """待签交易:只有字段,没有 hash/回执。`data` 也接受 `input`。"""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    from_address: str = Field(alias="from", pattern=r"^0x[0-9a-fA-F]{40}$")
    to: str | None = Field(default=None, pattern=r"^0x[0-9a-fA-F]{40}$")
    value: str = "0x0"
    data: str = Field(default="0x", validation_alias=AliasChoices("data", "input"))


class AnalyzeRequest(BaseModel):
    """`POST /risk/analyze` 的入参:`tx_hash` 与 `unsigned_tx` 二选一。"""

    tx_hash: str | None = Field(default=None, min_length=3, max_length=200)
    # 目前启用的 EVM 链:1/56/137/42161/10/8453/43114/100/534352/59144
    chain_id: int = Field(default=1, ge=1)
    unsigned_tx: UnsignedTx | None = None
    # 发起这笔交易的 dApp URL 或域名;用于判断是否钓鱼站
    origin: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def _exactly_one_source(self) -> AnalyzeRequest:
        if bool(self.tx_hash) == bool(self.unsigned_tx):
            raise ValueError("tx_hash 与 unsigned_tx 必须且只能提供一个")
        return self
