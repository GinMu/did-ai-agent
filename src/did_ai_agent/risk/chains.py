"""多链注册表:chain_id → RPC / 元数据源 / 原生币 / 浏览器。

为什么要有这一层:`RpcSource` 之前写死了主网。加链不该改规则、不该改报告,
只该在配置里多写一个 chain_id;而"哪些链启用"是部署决策,不是代码决策。

公共端点(PublicNode)每条链一个域名,实测 chainId 见下表。元数据(合约验证状态):
Ethereum 用 Blockscout,BSC/Polygon/Arbitrum/Optimism/Base/Avalanche/Gnosis/Scroll/Linea
用 Sourcify(免 key)。拿不到时规则会显式降级为 `unknown`,不会假装"没问题";也可以用
`DID_AI_RISK_CHAIN_OVERRIDES` 指到自己的 Blockscout/代理。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any

from .source import UnsupportedChain


@dataclass(frozen=True)
class ChainConfig:
    """一条链的取证配置。`metadata_url=None` 表示没有可用的验证状态来源。"""

    chain_id: int
    name: str
    rpc_url: str
    metadata_url: str | None
    native_symbol: str
    explorer: str | None = None
    # blockscout: /api/v2/smart-contracts/{address};sourcify: /v2/contract/{chain}/{address}
    metadata_kind: str = "blockscout"


# 公共端点(PublicNode by Allnodes),无需 key、有限流;生产换自建节点只改这里/覆盖配置
KNOWN_CHAINS: dict[int, ChainConfig] = {
    1: ChainConfig(
        chain_id=1,
        name="Ethereum",
        rpc_url="https://ethereum-rpc.publicnode.com",
        metadata_url="https://eth.blockscout.com",
        native_symbol="ETH",
        explorer="https://etherscan.io",
    ),
    56: ChainConfig(
        chain_id=56,
        name="BNB Smart Chain",
        rpc_url="https://bsc-rpc.publicnode.com",
        metadata_url="https://sourcify.dev/server",
        metadata_kind="sourcify",
        native_symbol="BNB",
        explorer="https://bscscan.com",
    ),
    137: ChainConfig(
        chain_id=137,
        name="Polygon",
        rpc_url="https://polygon-bor-rpc.publicnode.com",
        metadata_url="https://sourcify.dev/server",
        metadata_kind="sourcify",
        native_symbol="POL",
        explorer="https://polygonscan.com",
    ),
    42161: ChainConfig(
        chain_id=42161,
        name="Arbitrum One",
        rpc_url="https://arbitrum-one-rpc.publicnode.com",
        metadata_url="https://sourcify.dev/server",
        metadata_kind="sourcify",
        native_symbol="ETH",
        explorer="https://arbiscan.io",
    ),
    10: ChainConfig(
        chain_id=10,
        name="Optimism",
        rpc_url="https://optimism-rpc.publicnode.com",
        metadata_url="https://sourcify.dev/server",
        metadata_kind="sourcify",
        native_symbol="ETH",
        explorer="https://optimistic.etherscan.io",
    ),
    8453: ChainConfig(
        chain_id=8453,
        name="Base",
        rpc_url="https://base-rpc.publicnode.com",
        metadata_url="https://sourcify.dev/server",
        metadata_kind="sourcify",
        native_symbol="ETH",
        explorer="https://basescan.org",
    ),
    43114: ChainConfig(
        chain_id=43114,
        name="Avalanche C-Chain",
        rpc_url="https://avalanche-c-chain-rpc.publicnode.com",
        metadata_url="https://sourcify.dev/server",
        metadata_kind="sourcify",
        native_symbol="AVAX",
        explorer="https://snowtrace.io",
    ),
    100: ChainConfig(
        chain_id=100,
        name="Gnosis",
        rpc_url="https://gnosis-rpc.publicnode.com",
        metadata_url="https://sourcify.dev/server",
        metadata_kind="sourcify",
        native_symbol="xDAI",
        explorer="https://gnosisscan.io",
    ),
    534352: ChainConfig(
        chain_id=534352,
        name="Scroll",
        rpc_url="https://scroll-rpc.publicnode.com",
        metadata_url="https://sourcify.dev/server",
        metadata_kind="sourcify",
        native_symbol="ETH",
        explorer="https://scrollscan.com",
    ),
    59144: ChainConfig(
        chain_id=59144,
        name="Linea",
        rpc_url="https://linea-rpc.publicnode.com",
        metadata_url="https://sourcify.dev/server",
        metadata_kind="sourcify",
        native_symbol="ETH",
        explorer="https://lineascan.build",
    ),
}


def _parse_ids(raw: str) -> list[int]:
    ids: list[int] = []
    for part in str(raw).split(","):
        text = part.strip()
        if not text:
            continue
        try:
            ids.append(int(text))
        except ValueError as exc:
            raise ValueError(f"DID_AI_RISK_CHAINS 里有非法 chain id:{text!r}") from exc
    return ids


def _apply_overrides(
    chains: dict[int, ChainConfig], raw: str, enabled: set[int]
) -> dict[int, ChainConfig]:
    """覆盖或新增**已启用**的链:`{"56": {"rpc_url": "https://..."}}`。

    只作用于 `enabled` 里的链:写一条覆盖不该意外把链打开。
    """
    if not raw.strip():
        return chains
    try:
        data: Any = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"DID_AI_RISK_CHAIN_OVERRIDES 不是合法 JSON:{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("DID_AI_RISK_CHAIN_OVERRIDES 必须是对象")
    for key, patch in data.items():
        try:
            chain_id = int(key)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"覆盖配置里的 chain id 非法:{key!r}") from exc
        if chain_id not in enabled:
            continue
        if not isinstance(patch, dict):
            raise ValueError(f"chain {chain_id} 的覆盖配置必须是对象")
        base = chains.get(chain_id) or KNOWN_CHAINS.get(chain_id)
        if base is None:
            base = ChainConfig(
                chain_id=chain_id,
                name=f"chain {chain_id}",
                rpc_url=str(patch.get("rpc_url", "")),
                metadata_url=None,
                native_symbol=str(patch.get("native_symbol", "ETH")),
                metadata_kind="blockscout",
            )
        unknown = set(patch) - {
            "name",
            "rpc_url",
            "metadata_url",
            "native_symbol",
            "explorer",
            "metadata_kind",
        }
        if unknown:
            raise ValueError(f"chain {chain_id} 的覆盖字段未知:{sorted(unknown)}")
        updated = replace(base, **patch)
        if "metadata_url" in patch and "metadata_kind" not in patch:
            updated = replace(updated, metadata_kind=_metadata_kind(updated.metadata_url))
        chains[chain_id] = updated
    return chains


def _metadata_kind(url: str | None) -> str:
    return "sourcify" if url and "sourcify" in url else "blockscout"


def build_chains(settings: Any) -> dict[int, ChainConfig]:
    """按配置构造"启用的链"。非法配置在启动时直接报错,而不是请求时才炸。"""
    enabled = _parse_ids(getattr(settings, "risk_chains", "1"))
    if not enabled:
        raise ValueError("DID_AI_RISK_CHAINS 不能为空")
    chains = {chain_id: KNOWN_CHAINS[chain_id] for chain_id in enabled if chain_id in KNOWN_CHAINS}
    chains = _apply_overrides(
        chains,
        getattr(settings, "risk_chain_overrides", "") or "",
        set(enabled),
    )
    missing = [chain_id for chain_id in enabled if chain_id not in chains]
    if missing:
        raise ValueError(f"未知的 chain id:{missing};请在 DID_AI_RISK_CHAIN_OVERRIDES 里补 rpc_url")
    for chain in chains.values():
        if not chain.rpc_url:
            raise ValueError(f"chain {chain.chain_id} 缺少 rpc_url")
    return chains


def get_chain(chains: dict[int, ChainConfig], chain_id: int) -> ChainConfig:
    chain = chains.get(chain_id)
    if chain is None:
        raise UnsupportedChain(f"未启用的链:{chain_id}(已启用:{sorted(chains) or '无'})")
    return chain


def describe(chains: dict[int, ChainConfig]) -> list[dict[str, Any]]:
    """给 `GET /risk/chains` 用的可公开描述(不暴露内部 URL 之外的东西)。"""
    return [
        {
            "chain_id": chain.chain_id,
            "name": chain.name,
            "native_symbol": chain.native_symbol,
            "has_metadata": chain.metadata_url is not None,
            "explorer": chain.explorer,
        }
        for chain in sorted(chains.values(), key=lambda item: item.chain_id)
    ]
