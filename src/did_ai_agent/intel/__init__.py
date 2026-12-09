"""地址情报:本地 SQLite(查询/增量同步)+ 公开数据源适配。

    store = IntelStore.open("data/intel/intel.sqlite", create=True)
    update_all(store)                 # 按 ETag 增量拉取
    facts = store.enrich(facts)       # 把命中结果与标签填进 facts

数据源说明见 `update.py`(ScamSniffer 地址库已停更,只作历史黑名单)。
"""

from .goplus import GoPlusClient, GoPlusError, GoPlusIntel, goplus_sign
from .store import Flag, IntelStore, Label, SyncStats
from .update import (
    ETH_LABELS_ACCOUNTS,
    SCAMSNIFFER_ADDRESSES,
    SOURCES,
    SourceSpec,
    UpdateError,
    UpdateResult,
    parse_flags,
    parse_labels,
    update_all,
    update_source,
)

__all__ = [
    "ETH_LABELS_ACCOUNTS",
    "SCAMSNIFFER_ADDRESSES",
    "SOURCES",
    "Flag",
    "GoPlusClient",
    "GoPlusError",
    "GoPlusIntel",
    "IntelStore",
    "Label",
    "SourceSpec",
    "SyncStats",
    "UpdateError",
    "UpdateResult",
    "goplus_sign",
    "parse_flags",
    "parse_labels",
    "update_all",
    "update_source",
]
