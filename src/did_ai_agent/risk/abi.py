"""最小内置 ABI:只覆盖 P0 规则需要的方法,先把常见路径解出来。

不引入完整 ABI 库的原因:解码要依赖合约 ABI,而 ABI 要联网取(Etherscan/Blockscout/Sourcify)。
先用"内置选择器 + 定长参数"覆盖 ERC-20/ERC-721 最常见的几种调用,剩下的等真实 ABI 接上再补。

解出来的 `amount` 统一成十进制字符串(而不是 int),因为 uint256 超出 JSON 安全整数范围。
"""

from __future__ import annotations

from typing import Any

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
