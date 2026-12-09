"""通过公共 JSON-RPC + Blockscout 为已上链交易取证。

只做三件只读的事:

1. `eth_getTransactionByHash` / `eth_getTransactionReceipt`:交易与回执;
2. 内置选择器解码 calldata(`abi.py`),拿不到 ABI 时保留 selector;
3. `eth_getCode` 区分 EOA/合约,合约再问 Blockscout 的验证状态与名字。

模拟(simulation)这一步还没接:所以净流出规则会显式降级成"缺数据",而不是猜。
公共端点有限流,失败一律转成 `SourceUnavailable`(接口层 503),让调用方知道"这次没查成",
而不是"这笔交易没问题"。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import httpx

from .abi import decode_input
from .chains import ChainConfig, get_chain
from .facts import ContractInfo, DecodedCall, TxFacts
from .source import SourceUnavailable, TxNotFound


def _host(url: str) -> str:
    return url.split("//")[-1].split("/")[0]


class RpcSource:
    """主网只读取证。`client` 可注入,测试里不用起真网络。"""

    def __init__(
        self,
        chains: Mapping[int, ChainConfig],
        timeout: float = 5.0,
        client: Any | None = None,
    ) -> None:
        self._chains = dict(chains)
        self._client = client or httpx.Client(timeout=timeout)

    # ── 对外 ────────────────────────────────────────────────────────────
    def fetch(self, tx_hash: str, chain_id: int) -> TxFacts:
        chain = get_chain(self._chains, chain_id)

        tx = self._rpc(chain, "eth_getTransactionByHash", [tx_hash])
        if not tx:
            raise TxNotFound(f"链上找不到交易 {tx_hash}")
        receipt = self._rpc(chain, "eth_getTransactionReceipt", [tx_hash])
        if not receipt:
            raise TxNotFound(f"交易 {tx_hash} 还没有回执(可能仍在打包)")

        to = (tx.get("to") or "").lower() or None
        calls: list[DecodedCall] = []
        contracts: dict[str, ContractInfo] = {}
        if to:
            selector, function, args = decode_input(tx.get("input"))
            calls.append(DecodedCall(target=to, selector=selector, function=function, args=args))
            contracts[to] = self._contract_info(chain, to)

        status = "success"
        raw_status = receipt.get("status")
        if raw_status is not None and int(raw_status, 16) != 1:
            status = "failed"

        return TxFacts(
            tx_hash=tx_hash.lower(),
            chain_id=chain.chain_id,
            status=status,
            sender=str(tx.get("from", "")).lower(),
            to=to,
            value_wei=str(int(tx.get("value") or "0x0", 16)),
            calls=calls,
            contracts=contracts,
            simulation=None,
            tool_versions={
                "rpc": _host(chain.rpc_url),
                "metadata": _host(chain.metadata_url) if chain.metadata_url else "none",
                "decoder": "builtin-1",
            },
        )

    # ── JSON-RPC ────────────────────────────────────────────────────────
    def _rpc(self, chain: ChainConfig, method: str, params: list[Any]) -> Any:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        try:
            response = self._client.post(chain.rpc_url, json=payload)
        except httpx.HTTPError as exc:
            raise SourceUnavailable(f"RPC 不可达:{exc}") from exc
        if response.status_code != 200:
            raise SourceUnavailable(f"RPC 返回 HTTP {response.status_code}")
        try:
            body = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise SourceUnavailable("RPC 返回了非 JSON 响应") from exc
        if isinstance(body, dict) and body.get("error"):
            message = str((body.get("error") or {}).get("message", "unknown"))
            raise SourceUnavailable(f"RPC 错误:{message}")
        return body.get("result") if isinstance(body, dict) else None

    # ── 合约元数据 ──────────────────────────────────────────────────────
    def _contract_info(self, chain: ChainConfig, address: str) -> ContractInfo:
        code = self._rpc(chain, "eth_getCode", [address, "latest"])
        if not code or code in {"0x", "0x0"}:
            return ContractInfo(address=address, is_contract=False)

        verified, name = self._metadata(chain, address)
        return ContractInfo(address=address, name=name, is_contract=True, verified=verified)

    def _metadata(self, chain: ChainConfig, address: str) -> tuple[bool | None, str | None]:
        """查不到(没配元数据源/404/超时)就返回 None,让规则显式降级,而不是判"未验证"。"""
        if not chain.metadata_url:
            return None, None
        try:
            response = self._client.get(
                f"{chain.metadata_url.rstrip('/')}/api/v2/smart-contracts/{address}"
            )
        except httpx.HTTPError:
            return None, None
        if response.status_code != 200:
            return None, None
        try:
            data = response.json()
        except (ValueError, json.JSONDecodeError):
            return None, None
        if not isinstance(data, dict):
            return None, None
        return bool(data.get("is_verified")), data.get("name")
