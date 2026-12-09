"""4byte 目录:把未知 selector 解析成函数签名。

只在合约没有 ABI 时兜底,而且**不参与定级**:拿到的只是名字(比如
`swapExactTokensForTokens(uint256,...)`),没有参数类型就无法可靠解码参数。
失败一律返回 None —— 解码是增强信息,不该让整笔分析失败。

目录地址:https://www.4byte.directory(公开、限流)。
"""

from __future__ import annotations

from typing import Any

import httpx


class FourByteClient:
    def __init__(
        self,
        base_url: str = "https://www.4byte.directory",
        timeout: float = 3.0,
        client: Any | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.Client(timeout=timeout)
        self._cache: dict[str, str | None] = {}

    def lookup(self, selector: str) -> str | None:
        """selector → text_signature;查不到/失败返回 None(负结果也缓存)。"""
        key = selector.lower()
        if key in self._cache:
            return self._cache[key]

        try:
            response = self._client.get(
                f"{self._base_url}/api/v1/signatures/",
                params={"hex_signature": key},
            )
        except httpx.HTTPError:
            self._cache[key] = None
            return None
        if response.status_code != 200:
            self._cache[key] = None
            return None
        try:
            payload = response.json()
        except ValueError:
            self._cache[key] = None
            return None
        results = payload.get("results") if isinstance(payload, dict) else None
        if not results:
            self._cache[key] = None
            return None
        signature = results[0].get("text_signature")
        self._cache[key] = signature
        return signature
