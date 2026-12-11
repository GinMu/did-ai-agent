"""calldata 解码:合约 ABI(完整) + 内置选择器(兜底)。

- `decode_with_abi`:用 Blockscout 拿到的 ABI 解码任意函数,支持 tuple/动态数组;
- `decode_input`:内置的选择器表,覆盖 ERC-20/721 最常见调用,合约没有 ABI 时用;
- `encode_call`:拼只读调用(allowance 查询用)。

解出来的 `amount` 统一成十进制字符串(而不是 int),因为 uint256 超出 JSON 安全整数范围。
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from eth_abi import decode as _abi_decode
from eth_abi import encode as _abi_encode
from eth_utils import keccak

# selector → (函数名, ((参数名, 类型), ...))
SELECTORS: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {
    "0x095ea7b3": ("approve", (("spender", "address"), ("amount", "uint256"))),
    "0x39509351": ("increaseAllowance", (("spender", "address"), ("amount", "uint256"))),
    "0xa9059cbb": ("transfer", (("to", "address"), ("amount", "uint256"))),
    "0x23b872dd": (
        "transferFrom",
        (("from", "address"), ("to", "address"), ("amount", "uint256")),
    ),
    "0xa22cb465": ("setApprovalForAll", (("operator", "address"), ("approved", "bool"))),
}


@lru_cache(maxsize=1024)
def selector_of(signature: str) -> str:
    """`approve(address,uint256)` → `0x095ea7b3`。"""
    return "0x" + keccak(text=signature)[:4].hex()


# Permit2 的 approve 与 ERC-20 同名但参数不同;靠 selector 区分,token 在参数里
SELECTORS.update(
    {
        selector_of("approve(address,address,uint160,uint48)"): (
            "approve",
            (
                ("token", "address"),
                ("spender", "address"),
                ("amount", "uint160"),
                ("expiration", "uint48"),
            ),
        )
    }
)


def _abi_type(spec: dict[str, Any]) -> str:
    """把 ABI input 转成 eth_abi 的类型字符串(处理 tuple 及其数组)。"""
    kind = str(spec.get("type", ""))
    if kind.startswith("tuple"):
        inner = ",".join(_abi_type(component) for component in spec.get("components") or [])
        return f"({inner}){kind[len('tuple') :]}"
    return kind


def _jsonable(value: Any) -> Any:
    if isinstance(value, bytes):
        return "0x" + value.hex()
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def decode_with_abi(
    data: str | None, abi: list[dict[str, Any]]
) -> tuple[str | None, dict[str, Any]]:
    """用合约 ABI 完整解码 calldata(支持 tuple/动态数组等)。

    返回 (函数名, 参数);ABI 里没有这个 selector 时返回 (None, {})。
    解码失败(ABI 不全/数据截断)时保留函数名、参数为空 —— 至少能说清"调了什么"。
    """
    if not data or not isinstance(data, str) or len(data) < 10:
        return None, {}
    selector = data[:10].lower()
    for entry in abi:
        if entry.get("type") != "function":
            continue
        name = entry.get("name")
        inputs = entry.get("inputs") or []
        if not name:
            continue
        signature = f"{name}({','.join(_abi_type(item) for item in inputs)})"
        if selector_of(signature) != selector:
            continue
        try:
            values = _abi_decode([_abi_type(item) for item in inputs], bytes.fromhex(data[10:]))
        except Exception:  # noqa: BLE001 - 任意解码失败都降级为"只知道函数名"
            return name, {}
        args = {
            (spec.get("name") or f"arg{index}"): _jsonable(value)
            for index, (spec, value) in enumerate(zip(inputs, values, strict=False))
        }
        return name, args
    return None, {}


def encode_call(signature: str, types: list[str], values: list[Any]) -> str:
    """拼一个只读调用(selector + ABI 编码参数),用于 eth_call。"""
    return selector_of(signature) + _abi_encode(types, values).hex()


def _decode_word(word: str, kind: str) -> Any:
    if kind == "address":
        return "0x" + word[-40:]
    if kind == "bool":
        return int(word, 16) != 0
    return str(int(word, 16))


def decode_input(data: str | None) -> tuple[str | None, str | None, dict[str, Any]]:
    """把 calldata 解成 (selector, 函数名, 参数)。

    未知 selector 保留 selector、函数名为 None:取证层要能区分"没解出来"和"没调用"。
    """
    if not data or not isinstance(data, str):
        return None, None, {}
    text = data.lower()
    if not text.startswith("0x") or len(text) < 10:
        return None, None, {}
    selector = text[:10]
    entry = SELECTORS.get(selector)
    if entry is None:
        return selector, None, {}
    function, fields = entry
    body = text[10:]
    args: dict[str, Any] = {}
    for index, (name, kind) in enumerate(fields):
        word = body[index * 64 : (index + 1) * 64]
        if len(word) < 64:
            break
        args[name] = _decode_word(word, kind)
    return selector, function, args
