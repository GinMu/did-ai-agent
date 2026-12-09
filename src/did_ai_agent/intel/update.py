"""从公开数据源同步地址情报,按行增量写入本地 SQLite。

数据源(都是公开仓库,直接读 raw 文件):

| 来源 | 内容 | 更新方式 |
| --- | --- | --- |
| ScamSniffer `blacklist/address.json` | 钓鱼/诈骗地址(chain 0 = 所有链) | ETag + 行级 diff |
| eth-labels `data/json/accounts.json` | 地址标签(CEX/协议/项目) | ETag + 行级 diff |

注意:ScamSniffer 仓库的**地址库自 2024-02 起已停止更新**(现在只更新域名库)。
所以这个地址源只适合当"历史黑名单"用,不能当作完整的风险覆盖;结论里会带来源,
后续应补 GoPlus/SlowMist 等仍在更新的地址情报。域名库(`blacklist/domains.json`)
不在本次范围内 —— 它用于 dApp URL 风险,而不是交易的 `to`。

增量:304 直接跳过;200 时按 `(address, chain_id)` 对比新旧,只 insert/delete/replace
变化的行,并把 ETag 记进 `meta`,下次请求用 `If-None-Match`。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from .store import Flag, IntelStore, Label

_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")


class UpdateError(Exception):
    """同步失败(网络、格式、库不可用)。"""


@dataclass(frozen=True)
class SourceSpec:
    name: str
    url: str
    kind: Literal["flags", "labels"]
    chain_id: int = 0
    reason: str = ""


SCAMSNIFFER_ADDRESSES = SourceSpec(
    name="scamsniffer-address",
    url="https://raw.githubusercontent.com/scamsniffer/scam-database/main/blacklist/address.json",
    kind="flags",
    chain_id=0,  # 地址库不带链信息:对所有 EVM 链生效
    reason="ScamSniffer 钓鱼地址库(地址库自 2024-02 起停更)",
)

ETH_LABELS_ACCOUNTS = SourceSpec(
    name="eth-labels-accounts",
    url="https://raw.githubusercontent.com/dawsbot/eth-labels/v1/data/json/accounts.json",
    kind="labels",
)

SOURCES: tuple[SourceSpec, ...] = (SCAMSNIFFER_ADDRESSES, ETH_LABELS_ACCOUNTS)


@dataclass
class UpdateResult:
    source: str
    status: Literal["updated", "not_modified"]
    added: int = 0
    removed: int = 0
    changed: int = 0
    items: int = 0
    etag: str | None = None


def _address(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text if _ADDRESS.match(text) else None


def parse_flags(spec: SourceSpec, payload: Any) -> list[Flag]:
    if not isinstance(payload, list):
        raise UpdateError(f"{spec.name}:期望字符串数组,拿到 {type(payload).__name__}")
    flags: list[Flag] = []
    for item in payload:
        if isinstance(item, str):
            address = _address(item)
        elif isinstance(item, dict):
            address = _address(item.get("address"))
        else:
            address = None
        if address:
            flags.append(Flag(address, spec.chain_id, spec.reason, spec.name))
    return flags


def parse_labels(spec: SourceSpec, payload: Any) -> list[Label]:
    if not isinstance(payload, list):
        raise UpdateError(f"{spec.name}:期望对象数组,拿到 {type(payload).__name__}")
    labels: list[Label] = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        address = _address(row.get("address"))
        chain_id = row.get("chainId")
        if not address or not isinstance(chain_id, int):
            continue
        name = row.get("nameTag") or row.get("label") or row.get("name")
        if not name:
            continue
        text = str(name).strip()
        # eth-labels 里有 "Null: 0x444...444" 这类占位标签,展示出来比没有更糟
        if text.lower().startswith(("null", "unknown")):
            continue
        labels.append(Label(address, chain_id, text, row.get("label"), spec.name))
    return labels


def update_source(
    store: IntelStore,
    spec: SourceSpec,
    client: Any,
    *,
    force: bool = False,
) -> UpdateResult:
    """同步一个来源。带 ETag 时先发条件请求:304 就什么都不写。"""
    if not store.available:
        raise UpdateError("情报库不可用(先创建数据库)")

    meta = store.meta(spec.name) or {}
    headers: dict[str, str] = {}
    if meta.get("etag") and not force:
        headers["If-None-Match"] = str(meta["etag"])

    try:
        response = client.get(spec.url, headers=headers, follow_redirects=True)
    except httpx.HTTPError as exc:
        raise UpdateError(f"{spec.name}:请求失败 {exc}") from exc
    if response.status_code == 304:
        return UpdateResult(
            source=spec.name,
            status="not_modified",
            items=int(meta.get("items", 0)),
            etag=meta.get("etag"),
        )
    if response.status_code != 200:
        raise UpdateError(f"{spec.name}:HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise UpdateError(f"{spec.name}:响应不是 JSON") from exc

    if spec.kind == "flags":
        flags, labels = parse_flags(spec, payload), []
    else:
        flags, labels = [], parse_labels(spec, payload)

    stats = store.sync_source(spec.name, flags, labels)
    etag = response.headers.get("etag")
    store.set_meta(spec.name, etag, stats.items)
    return UpdateResult(
        source=spec.name,
        status="updated",
        added=stats.added,
        removed=stats.removed,
        changed=stats.changed,
        items=stats.items,
        etag=etag,
    )


def update_all(
    store: IntelStore,
    client: Any | None = None,
    *,
    force: bool = False,
    sources: tuple[SourceSpec, ...] = SOURCES,
) -> list[UpdateResult]:
    owns_client = client is None
    http = client or httpx.Client(timeout=60.0, follow_redirects=True)
    try:
        return [update_source(store, spec, http, force=force) for spec in sources]
    finally:
        if owns_client:
            http.close()
