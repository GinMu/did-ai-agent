"""交易来源(origin)的解析:钱包把 dApp 的 URL/域名带上来,用来判断是不是钓鱼站。"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit


class InvalidOrigin(ValueError):
    """origin 不是合法域名。"""


@dataclass(frozen=True)
class Origin:
    url: str
    domain: str


def parse_origin(value: str) -> Origin:
    """接受完整 URL 或裸域名;只保留 URL 原文与规范化后的 hostname。"""
    text = str(value or "").strip()
    if not text:
        raise InvalidOrigin("origin 不能为空")
    candidate = text if "://" in text else f"http://{text}"
    parsed = urlsplit(candidate)
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or "." not in host:
        raise InvalidOrigin(f"origin 不是合法域名:{value!r}")
    return Origin(url=text, domain=host)


def domain_candidates(domain: str) -> list[str]:
    """`a.b.example.com` → `a.b.example.com` / `b.example.com` / `example.com`。

    从最具体到最宽,和 ScamSniffer 的匹配方式一致:父域名被拉黑时子域名也应命中。
    """
    parts = domain.lower().rstrip(".").split(".")
    if len(parts) < 2:
        return []
    return [".".join(parts[index:]) for index in range(len(parts) - 1)]
