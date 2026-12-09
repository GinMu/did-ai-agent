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
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from .store import DomainFlag, Flag, IntelStore, Label

_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")


class UpdateError(Exception):
    """同步失败(网络、格式、库不可用)。"""


@dataclass(frozen=True)
class SourceSpec:
    name: str
    url: str
    kind: Literal["flags", "labels", "domains"]
    chain_id: int = 0
    reason: str = ""
    # 特殊格式:"" 按 kind 默认(json-list / json-labels)
    parser: Literal["", "ofac-xml", "chainalysis-index", "domain-list"] = ""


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

SCAMSNIFFER_DOMAINS = SourceSpec(
    name="scamsniffer-domains",
    url="https://raw.githubusercontent.com/scamsniffer/scam-database/main/blacklist/domains.json",
    kind="domains",
    reason="ScamSniffer 钓鱼域名库",
    parser="domain-list",
)

OFAC_SANCTIONS = SourceSpec(
    name="ofac-sanctions",
    url="https://sanctionslistservice.ofac.treas.gov/api/PublicationPreview/exports/SDN.XML",
    kind="flags",
    chain_id=0,
    reason="OFAC 制裁名单",
    parser="ofac-xml",
)

CHAINALYSIS_SANCTIONS = SourceSpec(
    name="chainalysis-sanctions",
    url=(
        "https://raw.githubusercontent.com/0xsequence/chainalysis/"
        "master/index/sanctioned_addresses.json"
    ),
    kind="flags",
    chain_id=0,
    reason="Chainalysis 制裁名单(链上 Oracle 索引)",
    parser="chainalysis-index",
)

SOURCES: tuple[SourceSpec, ...] = (
    SCAMSNIFFER_ADDRESSES,
    ETH_LABELS_ACCOUNTS,
    OFAC_SANCTIONS,
    CHAINALYSIS_SANCTIONS,
    SCAMSNIFFER_DOMAINS,
)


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


def parse_ofac_flags(spec: SourceSpec, text: str) -> list[Flag]:
    """OFAC SDN XML:取所有 `Digital Currency Address` 里的 0x 地址(公共领域)。

    只保留 42 位十六进制地址(EVM);BTC/TRX 等非 EVM 地址在这里没有用。
    """
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise UpdateError(f"{spec.name}:XML 解析失败:{exc}") from exc
    addresses: set[str] = set()
    for element in root.iter():
        if not element.tag.endswith("id"):
            continue
        fields = {child.tag.rsplit("}", 1)[-1]: (child.text or "").strip() for child in element}
        if "Digital Currency Address" not in fields.get("idType", ""):
            continue
        address = _address(fields.get("idNumber"))
        if address:
            addresses.add(address)
    return sorted(
        (Flag(address, spec.chain_id, spec.reason, spec.name) for address in addresses),
        key=lambda flag: flag.address,
    )


def parse_chainalysis_index(spec: SourceSpec, payload: Any) -> list[Flag]:
    """0xsequence/chainalysis 的索引:`[{blockNum, blockHash, addrs: [...]}]`。"""
    if not isinstance(payload, list):
        raise UpdateError(f"{spec.name}:期望数组,拿到 {type(payload).__name__}")
    addresses: set[str] = set()
    for block in payload:
        if not isinstance(block, dict):
            continue
        for item in block.get("addrs") or []:
            address = _address(item)
            if address:
                addresses.add(address)
    return sorted(
        (Flag(address, spec.chain_id, spec.reason, spec.name) for address in addresses),
        key=lambda flag: flag.address,
    )


_DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


def parse_domains(spec: SourceSpec, payload: Any) -> list[DomainFlag]:
    if not isinstance(payload, list):
        raise UpdateError(f"{spec.name}:期望字符串数组,拿到 {type(payload).__name__}")
    domains: set[str] = set()
    for item in payload:
        if not isinstance(item, str):
            continue
        domain = item.strip().lower().rstrip(".")
        if len(domain) <= 253 and _DOMAIN.match(domain):
            domains.add(domain)
    return sorted(
        (DomainFlag(domain, spec.reason, spec.name) for domain in domains),
        key=lambda flag: flag.domain,
    )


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
    if spec.kind == "domains":
        try:
            payload = response.json()
        except ValueError as exc:
            raise UpdateError(f"{spec.name}:响应不是 JSON") from exc
        domains = parse_domains(spec, payload)
        stats = store.sync_domains(spec.name, domains)
        store.set_meta(spec.name, response.headers.get("etag"), stats.items)
        return UpdateResult(
            source=spec.name,
            status="updated",
            added=stats.added,
            removed=stats.removed,
            changed=stats.changed,
            items=stats.items,
            etag=response.headers.get("etag"),
        )

    if spec.parser == "ofac-xml":
        flags = parse_ofac_flags(spec, response.text)
        labels = []
    else:
        try:
            payload = response.json()
        except ValueError as exc:
            raise UpdateError(f"{spec.name}:响应不是 JSON") from exc
        if spec.parser == "chainalysis-index":
            flags, labels = parse_chainalysis_index(spec, payload), []
        elif spec.kind == "flags":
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
