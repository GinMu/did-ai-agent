"""风险分析服务:把"取证 → 情报 → 规则"串起来,HTTP 接口和 Agent 工具共用。

持有的是 runtime 引用而不是各个依赖的快照:测试替换 runtime.fact_source / intel / goplus
之后,服务立刻用新的依赖,不需要重建。
"""

from __future__ import annotations

import time
from typing import Any

from .engine import analyze as analyze_facts
from .origin import Origin, parse_origin
from .rules import RULES_VERSION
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
        report, _cached = self.analyze_cached(
            tx_hash=tx_hash,
            unsigned_tx=unsigned_tx,
            chain_id=chain_id,
            origin=origin,
        )
        return report

    def analyze_cached(
        self,
        *,
        tx_hash: str | None = None,
        unsigned_tx: UnsignedTx | None = None,
        chain_id: int = 1,
        origin: str | None = None,
    ) -> tuple[RiskReport, bool]:
        """返回 (报告, 是否命中缓存)。unsignedTx 不缓存(依赖当前链上状态)。"""
        runtime = self._runtime
        parsed_origin = parse_origin(origin) if origin else None
        key = None
        if tx_hash and unsigned_tx is None:
            key = (
                RULES_VERSION,
                chain_id,
                tx_hash.lower(),
                parsed_origin.url if parsed_origin else None,
            )
            cached = runtime.risk_cache.get(key)
            if cached is not None:
                runtime.metrics.inc("risk_cache_total", result="hit")
                return cached.model_copy(deep=True), True

        report = self._run(
            tx_hash=tx_hash,
            unsigned_tx=unsigned_tx,
            chain_id=chain_id,
            origin=parsed_origin,
        )
        if key is not None:
            runtime.risk_cache.put(key, report)
        runtime.metrics.inc("risk_cache_total", result="miss")
        return report, False

    def _run(
        self,
        *,
        tx_hash: str | None,
        unsigned_tx: UnsignedTx | None,
        chain_id: int,
        origin: Origin | None,
    ) -> RiskReport:
        runtime = self._runtime
        source = runtime.fact_source
        started = time.perf_counter()
        try:
            if unsigned_tx is not None:
                handler = getattr(source, "fetch_unsigned", None)
                if handler is None:
                    raise UnsignedRequiresRpc("unsigned_tx 需要 rpc 数据源(不能是 fixture)")
                facts = handler(chain_id, unsigned_tx)
            else:
                if not tx_hash:
                    raise FactSourceError("缺少 tx_hash")
                facts = source.fetch(tx_hash, chain_id)
        except FactSourceError as exc:
            runtime.metrics.inc(
                "risk_provider_errors_total", provider="rpc", error=type(exc).__name__
            )
            raise
        finally:
            runtime.metrics.observe(
                "risk_provider_latency_ms",
                (time.perf_counter() - started) * 1000,
                provider="rpc",
            )

        if origin is not None:
            facts = facts.model_copy(update={"origin": origin.url, "origin_domain": origin.domain})

        # 情报库缺失/未更新时 enrich 会把对应 loaded 标成 False,规则据此降级
        started = time.perf_counter()
        facts = runtime.intel.enrich(facts)
        runtime.metrics.observe(
            "risk_provider_latency_ms",
            (time.perf_counter() - started) * 1000,
            provider="intel",
        )
        if runtime.goplus is not None:
            started = time.perf_counter()
            facts = runtime.goplus.enrich(facts)
            runtime.metrics.observe(
                "risk_provider_latency_ms",
                (time.perf_counter() - started) * 1000,
                provider="goplus",
            )

        report = analyze_facts(facts)
        runtime.metrics.inc("agent_risk_analysis_total", verdict=report.verdict.level.value)
        for finding in report.findings:
            runtime.metrics.inc(
                "risk_rule_finding_total",
                rule_id=finding.rule_id,
                severity=finding.severity.value,
            )
        return report
