"""B 线:以太坊交易风险分析(先支持已上链交易)。

对外只有两件事:

    analyze(facts) -> RiskReport     纯规则,确定性、可回归
    build_fact_source(settings)      取证数据从哪来(fixture / RPC)

报告契约见 `schema.py`,规则见 `rules.py`,聚合见 `engine.py`。
"""

from .chains import KNOWN_CHAINS, ChainConfig, build_chains, describe, get_chain
from .engine import analyze
from .facts import ApprovalFact, ContractInfo, DecodedCall, TxFacts
from .schema import (
    AnalyzeRequest,
    AssetChange,
    Finding,
    ReportMeta,
    RiskReport,
    Severity,
    SimulationReport,
    UnsignedTx,
    Verdict,
    VerdictLevel,
)
from .source import (
    FactSource,
    FactSourceError,
    SourceUnavailable,
    TxNotFound,
    UnsignedRequiresRpc,
    UnsupportedChain,
    build_fact_source,
)

__all__ = [
    "AnalyzeRequest",
    "ApprovalFact",
    "AssetChange",
    "ChainConfig",
    "KNOWN_CHAINS",
    "ContractInfo",
    "DecodedCall",
    "FactSource",
    "FactSourceError",
    "Finding",
    "ReportMeta",
    "RiskReport",
    "Severity",
    "SimulationReport",
    "SourceUnavailable",
    "UnsignedTx",
    "TxFacts",
    "TxNotFound",
    "UnsignedRequiresRpc",
    "UnsupportedChain",
    "Verdict",
    "VerdictLevel",
    "analyze",
    "build_chains",
    "build_fact_source",
    "describe",
    "get_chain",
]
