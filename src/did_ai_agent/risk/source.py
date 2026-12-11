"""事实来源适配器:fixture(现在)与 RPC(下一步)共用同一个接口。

`analyze()` 只吃 `TxFacts`,所以数据从哪来不影响规则。现在用 fixture 把链路跑通;
接真实节点时只新增一个 `RpcSource.fetch()`,规则与报告不用动。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Protocol

from .facts import TxFacts


class FactSourceError(Exception):
    """取证失败(配置错、数据坏)。"""


class TxNotFound(FactSourceError):
    """没有这笔交易的取证数据。"""


class SourceUnavailable(FactSourceError):
    """数据源不可用(没接通、超时、限流)。"""


class UnsupportedChain(FactSourceError):
    """链没接(公共端点目前只接主网)。"""


class UnsignedRequiresRpc(FactSourceError):
    """待签交易需要 rpc 源(它要查当前链上状态)。"""


class FactSource(Protocol):
    def fetch(self, tx_hash: str, chain_id: int) -> TxFacts: ...


# fixture 文件名只允许这些字符,顺带挡住路径穿越
_SAFE_ID = re.compile(r"^[0-9A-Za-z_-]{1,80}$")


class FixtureSource:
    """从目录读 `<tx_hash>.json`;用于演示、测试与评测集回放。"""

    def __init__(self, directory: str | Path) -> None:
        self._directory = Path(directory)

    def fetch(self, tx_hash: str, chain_id: int) -> TxFacts:
        name = tx_hash.strip()
        if not _SAFE_ID.match(name):
            raise FactSourceError("tx_hash 格式不合法")
        path = self._find(name)
        if path is None:
            raise TxNotFound(f"没有 {name} 的取证数据")
        try:
            data: Any = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise FactSourceError(f"fixture 读取失败:{exc}") from exc
        facts = TxFacts.model_validate(data)
        if facts.chain_id != chain_id:
            raise TxNotFound(f"{name} 不在 chain {chain_id} 上")
        return facts

    def _find(self, name: str) -> Path | None:
        for candidate in dict.fromkeys([name, name.lower()]):
            path = self._directory / f"{candidate}.json"
            if path.is_file():
                return path
        return None


class UnavailableSource:
    """占位:配置了还没接通的来源时,请求返回 503 而不是 500。"""

    def __init__(self, reason: str) -> None:
        self._reason = reason

    def fetch(self, tx_hash: str, chain_id: int) -> TxFacts:
        raise SourceUnavailable(self._reason)


def build_fact_source(settings: Any, chains: Any | None = None) -> FactSource:
    """按配置选数据源;未知配置返回占位源,让服务能起来并明确报 503。"""
    source = getattr(settings, "risk_source", "fixture")
    if source == "fixture":
        return FixtureSource(getattr(settings, "risk_fixtures", "fixtures/risk"))
    if source == "rpc":
        from .chains import build_chains
        from .fourbyte import FourByteClient
        from .rpc import RpcSource

        fourbyte = (
            FourByteClient(getattr(settings, "risk_fourbyte_url", "https://www.4byte.directory"))
            if getattr(settings, "risk_fourbyte", True)
            else None
        )
        return RpcSource(
            chains or build_chains(settings),
            timeout=getattr(settings, "risk_http_timeout", 5.0),
            fourbyte=fourbyte,
        )
    return UnavailableSource(f"数据源 {source!r} 尚未接通(当前支持 fixture、rpc)")
