"""通过公共 JSON-RPC + Blockscout 为已上链交易取证。

只做四件只读的事:

1. `eth_getTransactionByHash` / `eth_getTransactionReceipt`:交易与回执;
2. 解码 calldata:优先用 Blockscout 的 ABI(代理会再取实现的 ABI),其次内置选择器,
   最后用 4byte 目录兜底函数名;
3. 从 receipt 的 `Approval` 日志里还原授权(能覆盖 multicall/路由内部的授权),
   并 `eth_call` 查当前 `allowance`,区分"交易里授了无限"和"现在还是无限";
4. `eth_getCode` 区分 EOA/合约,合约再问验证状态与名字。

模拟(simulation)这一步还没接:所以净流出规则会显式降级成"缺数据",而不是猜。
公共端点有限流,失败一律转成 `SourceUnavailable`(接口层 503),让调用方知道"这次没查成",
而不是"这笔交易没问题"。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from .abi import decode_input, decode_with_abi, encode_call
from .chains import ChainConfig, get_chain
from .facts import (
    MAX_UINT256,
    PERMIT2_ADDRESS,
    ApprovalFact,
    ContractInfo,
    DecodedCall,
    OperatorApproval,
    TxFacts,
    approval_amount,
    approval_spender,
)
from .schema import UnsignedTx
from .source import SourceUnavailable, TxNotFound

# keccak("Approval(address,address,uint256)")
APPROVAL_TOPIC = "0x8c5be1e5ebec7d5bd14f71427d1e84f3dd0314c0f7b2291e5b200ac8c7c3b925"
# keccak("ApprovalForAll(address,address,bool)")
APPROVAL_FOR_ALL_TOPIC = "0x17307eab39ab6107e8899845ad3d59bd9653f200f220920489ca2b5937696c31"
# 常见授权函数的参数名(ABI 里的命名不统一)
_APPROVAL_FUNCTIONS = {"approve", "increaseallowance"}
_MAX_ABI_IMPLEMENTATIONS = 3


def _host(url: str) -> str:
    return url.split("//")[-1].split("/")[0]


def _wei(value: Any) -> str:
    text = str(value or "0x0")
    try:
        return str(int(text, 0))
    except ValueError:
        return "0"


class RpcSource:
    """主网只读取证。`client` / `fourbyte` 可注入,测试里不用起真网络。"""

    def __init__(
        self,
        chains: Mapping[int, ChainConfig],
        timeout: float = 5.0,
        client: Any | None = None,
        fourbyte: Any | None = None,
    ) -> None:
        self._chains = dict(chains)
        self._client = client or httpx.Client(timeout=timeout)
        self._fourbyte = fourbyte
        self._meta_cache: dict[tuple[int, str], dict[str, Any]] = {}
        self._abi_cache: dict[tuple[int, str], list[dict[str, Any]]] = {}
        self._code_cache: dict[tuple[int, str], str | None] = {}

    # ── 对外 ────────────────────────────────────────────────────────────
    def fetch(self, tx_hash: str, chain_id: int) -> TxFacts:
        chain = get_chain(self._chains, chain_id)

        tx = self._rpc(chain, "eth_getTransactionByHash", [tx_hash])
        if not tx:
            raise TxNotFound(f"链上找不到交易 {tx_hash}")
        receipt = self._rpc(chain, "eth_getTransactionReceipt", [tx_hash])
        if not receipt:
            raise TxNotFound(f"交易 {tx_hash} 还没有回执(可能仍在打包)")

        status = "success"
        raw_status = receipt.get("status")
        if raw_status is not None and int(raw_status, 16) != 1:
            status = "failed"

        return self._facts_from(
            chain,
            sender=str(tx.get("from", "")).lower(),
            to=(tx.get("to") or "").lower() or None,
            data=tx.get("input"),
            value_wei=_wei(tx.get("value")),
            receipt=receipt,
            status=status,
            tx_hash=tx_hash.lower(),
        )

    def fetch_unsigned(self, chain_id: int, tx: UnsignedTx) -> TxFacts:
        """待签交易:没有回执/日志,只能看 calldata + 当前链上状态。"""
        chain = get_chain(self._chains, chain_id)
        return self._facts_from(
            chain,
            sender=tx.from_address.lower(),
            to=tx.to.lower() if tx.to else None,
            data=tx.data,
            value_wei=_wei(tx.value),
            receipt=None,
            status="unsigned",
            tx_hash=None,
        )

    def _facts_from(
        self,
        chain: ChainConfig,
        *,
        sender: str,
        to: str | None,
        data: str | None,
        value_wei: str,
        receipt: dict[str, Any] | None,
        status: str,
        tx_hash: str | None,
    ) -> TxFacts:
        calls: list[DecodedCall] = []
        contracts: dict[str, ContractInfo] = {}
        approvals: list[ApprovalFact] = []
        operator_approvals: list[OperatorApproval] = []

        if to:
            abi = self._abi_for(chain, to)
            selector, function, args = self._decode(data, abi)
            calls.append(DecodedCall(target=to, selector=selector, function=function, args=args))
            contracts[to] = self._contract_info(chain, to)
            approval = self._approval_from_call(to, sender, function, args)
            if approval is not None:
                approvals.append(approval)
            operator = self._operator_from_call(to, sender, function, args)
            if operator is not None:
                operator_approvals.append(operator)

        if receipt is not None:
            approvals.extend(self._approvals_from_logs(receipt, sender))
            operator_approvals.extend(self._operator_approvals_from_logs(receipt, sender))

        approvals = self._dedupe_approvals(approvals)
        operator_approvals = self._dedupe_operators(operator_approvals)
        for approval in approvals:
            if approval.source == "permit2":
                approval.current_allowance = self._permit2_allowance(
                    chain, approval.token, approval.owner, approval.spender
                )
            else:
                approval.current_allowance = self._allowance(
                    chain, approval.token, approval.owner, approval.spender
                )
            token = approval.token.lower()
            # 授权规则需要 token(是否合约)与 spender(EOA/未验证)的元数据
            if token not in contracts:
                contracts[token] = self._contract_info(chain, token)
            spender = approval.spender.lower()
            if spender not in contracts:
                contracts[spender] = self._contract_info(chain, spender)
        for operator_approval in operator_approvals:
            operator_approval.operator_is_contract = self._is_contract(
                chain, operator_approval.operator
            )

        return TxFacts(
            tx_hash=tx_hash,
            chain_id=chain.chain_id,
            status=status,
            sender=sender,
            to=to,
            value_wei=value_wei,
            calls=calls,
            contracts=contracts,
            approvals=approvals,
            operator_approvals=operator_approvals,
            simulation=None,
            tool_versions={
                "rpc": _host(chain.rpc_url),
                "metadata": _host(chain.metadata_url) if chain.metadata_url else "none",
                "decoder": "abi+builtin+4byte" if self._fourbyte else "abi+builtin",
            },
        )

    # ── calldata 解码 ───────────────────────────────────────────────────
    def _decode(
        self, data: str | None, abi: list[dict[str, Any]]
    ) -> tuple[str | None, str | None, dict[str, Any]]:
        selector = data[:10].lower() if isinstance(data, str) and len(data) >= 10 else None

        name, args = decode_with_abi(data, abi)
        if name:
            return selector, name, args

        builtin_selector, builtin_name, builtin_args = decode_input(data)
        if builtin_name:
            return builtin_selector, builtin_name, builtin_args

        if selector and self._fourbyte is not None:
            signature = self._fourbyte.lookup(selector)
            if signature:
                # 只有签名,没有参数类型 → 只保留函数名
                return selector, signature.split("(", 1)[0], {}
        return selector, None, {}

    def _approval_from_call(
        self, token: str, owner: str, function: str | None, args: dict[str, Any]
    ) -> ApprovalFact | None:
        name = (function or "").lower()
        if name == "approve" and token.lower() == PERMIT2_ADDRESS:
            token_arg = args.get("token")
            spender = approval_spender(args)
            amount = approval_amount(args)
            if not token_arg or not spender or amount is None:
                return None
            return ApprovalFact(
                token=str(token_arg).lower(),
                owner=owner,
                spender=str(spender).lower(),
                amount=str(amount),
                source="permit2",
            )
        if name == "permit":
            spender = approval_spender(args)
            amount = approval_amount(args)
            if amount is None and args.get("allowed") is True:
                # DAI 风格的 permit:allowed=True 等价于无限额度
                amount = MAX_UINT256
            if not spender or amount is None:
                return None
            return ApprovalFact(
                token=token,
                owner=owner,
                spender=str(spender).lower(),
                amount=str(amount),
                source="permit",
            )
        if name not in _APPROVAL_FUNCTIONS:
            return None
        spender = approval_spender(args)
        amount = approval_amount(args)
        if not spender or amount is None:
            return None
        return ApprovalFact(
            token=token,
            owner=owner,
            spender=str(spender).lower(),
            amount=str(amount),
            source="calldata",
        )

    def _operator_from_call(
        self, token: str, owner: str, function: str | None, args: dict[str, Any]
    ) -> OperatorApproval | None:
        if (function or "").lower() != "setapprovalforall":
            return None
        operator = args.get("operator") or args.get("_operator")
        approved = args.get("approved")
        if not operator or approved is None:
            return None
        return OperatorApproval(
            token=token,
            owner=owner,
            operator=str(operator).lower(),
            approved=bool(approved),
            source="calldata",
        )

    @staticmethod
    def _approvals_from_logs(receipt: dict[str, Any], sender: str) -> list[ApprovalFact]:
        approvals: list[ApprovalFact] = []
        for log in receipt.get("logs") or []:
            topics = [str(topic).lower() for topic in log.get("topics") or []]
            if len(topics) < 3 or topics[0] != APPROVAL_TOPIC:
                continue
            owner = "0x" + topics[1][-40:]
            if owner != sender:
                continue  # 只关心这笔交易所有者自己的授权
            token = str(log.get("address") or "").lower()
            if not token:
                continue
            try:
                amount = int(str(log.get("data") or "0x0"), 16)
            except ValueError:
                continue
            approvals.append(
                ApprovalFact(
                    token=token,
                    owner=owner,
                    spender="0x" + topics[2][-40:],
                    amount=str(amount),
                    source="log",
                )
            )
        return approvals

    @staticmethod
    def _operator_approvals_from_logs(
        receipt: dict[str, Any], sender: str
    ) -> list[OperatorApproval]:
        approvals: list[OperatorApproval] = []
        for log in receipt.get("logs") or []:
            topics = [str(topic).lower() for topic in log.get("topics") or []]
            if len(topics) < 3 or topics[0] != APPROVAL_FOR_ALL_TOPIC:
                continue
            owner = "0x" + topics[1][-40:]
            if owner != sender:
                continue
            token = str(log.get("address") or "").lower()
            if not token:
                continue
            try:
                approved = int(str(log.get("data") or "0x0"), 16) != 0
            except ValueError:
                continue
            approvals.append(
                OperatorApproval(
                    token=token,
                    owner=owner,
                    operator="0x" + topics[2][-40:],
                    approved=approved,
                    source="log",
                )
            )
        return approvals

    @staticmethod
    def _dedupe_operators(
        approvals: list[OperatorApproval],
    ) -> list[OperatorApproval]:
        seen: set[tuple[str, str]] = set()
        unique: list[OperatorApproval] = []
        for approval in approvals:
            key = (approval.token, approval.operator)
            if key in seen:
                continue
            seen.add(key)
            unique.append(approval)
        return unique

    @staticmethod
    def _dedupe_approvals(approvals: list[ApprovalFact]) -> list[ApprovalFact]:
        seen: set[tuple[str, str, str]] = set()
        unique: list[ApprovalFact] = []
        for approval in approvals:
            key = (approval.token, approval.spender, approval.amount)
            if key in seen:
                continue
            seen.add(key)
            unique.append(approval)
        return unique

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
        except ValueError as exc:
            raise SourceUnavailable("RPC 返回了非 JSON 响应") from exc
        if isinstance(body, dict) and body.get("error"):
            message = str((body.get("error") or {}).get("message", "unknown"))
            raise SourceUnavailable(f"RPC 错误:{message}")
        return body.get("result") if isinstance(body, dict) else None

    # ── 授权额度 ────────────────────────────────────────────────────────
    def _allowance(self, chain: ChainConfig, token: str, owner: str, spender: str) -> str | None:
        data = encode_call("allowance(address,address)", ["address", "address"], [owner, spender])
        try:
            result = self._rpc(chain, "eth_call", [{"to": token, "data": data}, "latest"])
        except SourceUnavailable:
            return None  # 代币没实现 allowance/RPC 拒绝调用:降级,不影响主流程
        if not result or not isinstance(result, str) or result == "0x":
            return None
        try:
            return str(int(result, 16))
        except ValueError:
            return None

    def _permit2_allowance(
        self, chain: ChainConfig, token: str, owner: str, spender: str
    ) -> str | None:
        data = encode_call(
            "allowance(address,address,address)",
            ["address", "address", "address"],
            [owner, token, spender],
        )
        try:
            result = self._rpc(chain, "eth_call", [{"to": PERMIT2_ADDRESS, "data": data}, "latest"])
        except SourceUnavailable:
            return None
        if not result or not isinstance(result, str) or result == "0x":
            return None
        try:
            return str(int(result[:66], 16))
        except ValueError:
            return None

    def _is_contract(self, chain: ChainConfig, address: str) -> bool | None:
        key = (chain.chain_id, address)
        if key in self._code_cache:
            code = self._code_cache[key]
        else:
            try:
                code = self._rpc(chain, "eth_getCode", [address, "latest"])
            except SourceUnavailable:
                code = None
            self._code_cache[key] = code
        if code is None:
            return None
        return code not in {"0x", "0x0"}

    # ── 合约元数据与 ABI ────────────────────────────────────────────────
    def _contract_info(self, chain: ChainConfig, address: str) -> ContractInfo:
        code = self._rpc(chain, "eth_getCode", [address, "latest"])
        if not code or code in {"0x", "0x0"}:
            return ContractInfo(address=address, is_contract=False)

        meta = self._metadata(chain, address)
        return ContractInfo(
            address=address,
            name=meta.get("name"),
            is_contract=True,
            verified=meta.get("verified"),
        )

    def _abi_for(self, chain: ChainConfig, address: str) -> list[dict[str, Any]]:
        key = (chain.chain_id, address)
        if key in self._abi_cache:
            return self._abi_cache[key]

        meta = self._metadata(chain, address)
        abi: list[dict[str, Any]] = list(meta.get("abi") or [])
        # 代理合约:代理地址上的 ABI 只有 upgrade/admin,真正的业务函数在实现里
        for implementation in (meta.get("implementations") or [])[:_MAX_ABI_IMPLEMENTATIONS]:
            impl = (
                implementation.get("address_hash") or implementation.get("address") or ""
            ).lower()
            if impl:
                abi.extend(self._metadata(chain, impl).get("abi") or [])
        self._abi_cache[key] = abi
        return abi

    def _metadata(self, chain: ChainConfig, address: str) -> dict[str, Any]:
        """查不到(没配元数据源/404/超时)返回空 dict,让规则显式降级。"""
        if not chain.metadata_url:
            return {}
        key = (chain.chain_id, address)
        if key in self._meta_cache:
            return self._meta_cache[key]
        base = chain.metadata_url.rstrip("/")
        if chain.metadata_kind == "sourcify":
            url = f"{base}/v2/contract/{chain.chain_id}/{address}?fields=all"
        else:
            url = f"{base}/api/v2/smart-contracts/{address}"
        try:
            response = self._client.get(url)
        except httpx.HTTPError:
            self._meta_cache[key] = {}
            return {}
        if chain.metadata_kind == "sourcify":
            meta = self._sourcify_meta(response)
        else:
            meta = self._blockscout_meta(response)
        self._meta_cache[key] = meta
        return meta

    @staticmethod
    def _blockscout_meta(response: Any) -> dict[str, Any]:
        if response.status_code != 200:
            return {}
        try:
            data = response.json()
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            "verified": bool(data.get("is_verified")),
            "name": data.get("name"),
            "abi": data.get("abi") or [],
            "implementations": data.get("implementations") or [],
        }

    @staticmethod
    def _sourcify_meta(response: Any) -> dict[str, Any]:
        # 404 = 这条链上确实没有验证记录;其他错误当成"没查到",让规则降级
        if response.status_code == 404:
            return {"verified": False, "name": None, "abi": [], "implementations": []}
        if response.status_code != 200:
            return {}
        try:
            data = response.json()
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        matched = data.get("match") in {"match", "exact_match"}
        compilation = data.get("compilation") or {}
        return {
            "verified": matched,
            "name": compilation.get("name") if isinstance(compilation, dict) else None,
            "abi": data.get("abi") or [],
            "implementations": [],
        }
