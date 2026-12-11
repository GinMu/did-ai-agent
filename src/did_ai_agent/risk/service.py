"""风险分析服务:把"取证 → 情报 → 规则"串起来,HTTP 接口和 Agent 工具共用。

持有的是 runtime 引用而不是各个依赖的快照:测试替换 runtime.fact_source / intel / goplus
之后,服务立刻用新的依赖,不需要重建。
"""

from __future__ import annotations

from typing import Any

from .engine import analyze as analyze_facts
from .origin import parse_origin
from .schema import RiskReport, UnsignedTx
from .source import FactSourceError, UnsignedRequiresRpc


class RiskService:
    def __init__(self, runtime: Any) -> None:
        self._runtime = runtime

    def analyze(
        self,
        *,
        tx_hash: str | None = None,
        unsigned_tx: UnsignedTx | None = None,
        chain_id: int = 1,
        origin: str | None = None,
    ) -> RiskReport:
        runtime = self._runtime
        source = runtime.fact_source
        if unsigned_tx is not None:
            handler = getattr(source, "fetch_unsigned", None)
            if handler is None:
                raise UnsignedRequiresRpc("unsigned_tx 需要 rpc 数据源(不能是 fixture)")
            facts = handler(chain_id, unsigned_tx)
        else:
            if not tx_hash:
                raise FactSourceError("缺少 tx_hash")
            facts = source.fetch(tx_hash, chain_id)

        if origin:
            parsed = parse_origin(origin)
            facts = facts.model_copy(update={"origin": parsed.url, "origin_domain": parsed.domain})

        # 情报库缺失/未更新时 enrich 会把对应 loaded 标成 False,规则据此降级
        facts = runtime.intel.enrich(facts)
        if runtime.goplus is not None:
            facts = runtime.goplus.enrich(facts)

        report = analyze_facts(facts)
        runtime.metrics.inc("agent_risk_analysis_total", verdict=report.verdict.level.value)
        return report
