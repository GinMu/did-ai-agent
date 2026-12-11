"""本地地址情报库(SQLite):危险地址 + 地址标签。

两个用途分开存:

- `flags`:地址被标记为危险(钓鱼/诈骗),命中就给 Critical;
- `labels`:地址的人类可读名字(CEX、协议、代币),只用于展示与证据。

`chain_id = 0` 表示"所有 EVM 链"(ScamSniffer 的地址库不带链信息);查询时精确链优先。

为什么用 SQLite 而不是内存 dict:eth-labels 有十几万行,放内存是几十 MB;
按地址点查走主键索引更快,更新也能按行做 diff(见 `sync_source`)。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..risk.facts import TxFacts, counterparties, token_addresses
from ..risk.origin import domain_candidates

_SCHEMA = """
CREATE TABLE IF NOT EXISTS flags (
    address TEXT NOT NULL,
    chain_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (address, chain_id, source)
);
CREATE TABLE IF NOT EXISTS labels (
    address TEXT NOT NULL,
    chain_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    label TEXT,
    source TEXT NOT NULL,
    PRIMARY KEY (address, chain_id, source)
);
CREATE TABLE IF NOT EXISTS meta (
    source TEXT PRIMARY KEY,
    etag TEXT,
    fetched_at TEXT,
    items INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS domains (
    domain TEXT NOT NULL,
    reason TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (domain, source)
);
CREATE TABLE IF NOT EXISTS token_risks (
    token TEXT NOT NULL,
    chain_id INTEGER NOT NULL,
    flags TEXT NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (token, chain_id, source)
);
CREATE TABLE IF NOT EXISTS remote_checks (
    address TEXT NOT NULL,
    chain_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    reasons TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (address, chain_id, source)
);
"""


@dataclass(frozen=True)
class Flag:
    address: str
    chain_id: int
    reason: str
    source: str


@dataclass(frozen=True)
class Label:
    address: str
    chain_id: int
    name: str
    label: str | None
    source: str


@dataclass(frozen=True)
class DomainFlag:
    domain: str
    reason: str
    source: str


@dataclass(frozen=True)
class SyncStats:
    added: int = 0
    removed: int = 0
    changed: int = 0
    items: int = 0


class IntelStore:
    """只读查询 + 按来源增量同步。连接可跨线程(`check_same_thread=False` + 锁)。"""

    def __init__(self, connection: sqlite3.Connection | None, path: Path | None = None) -> None:
        self._conn = connection
        self._path = path
        self._lock = threading.Lock()

    # ── 构造 ────────────────────────────────────────────────────────────
    @classmethod
    def empty(cls) -> IntelStore:
        return cls(None, None)

    @classmethod
    def open(cls, path: str | Path, *, create: bool = False) -> IntelStore:
        file = Path(path)
        if not file.exists():
            if not create:
                return cls(None, file)
            file.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(file, check_same_thread=False)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(_SCHEMA)
        connection.commit()
        return cls(connection, file)

    @property
    def available(self) -> bool:
        return self._conn is not None

    @property
    def path(self) -> str | None:
        return str(self._path) if self._path else None

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # ── 查询 ────────────────────────────────────────────────────────────
    def flag(self, address: str, chain_id: int) -> Flag | None:
        if self._conn is None:
            return None
        address = address.lower()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT address, chain_id, reason, source FROM flags
                WHERE address = ? AND (chain_id = ? OR chain_id = 0)
                ORDER BY chain_id DESC, source LIMIT 1
                """,
                (address, chain_id),
            ).fetchone()
        return Flag(*row) if row else None

    def label(self, address: str, chain_id: int) -> Label | None:
        if self._conn is None:
            return None
        address = address.lower()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT address, chain_id, name, label, source FROM labels
                WHERE address = ? AND (chain_id = ? OR chain_id = 0)
                ORDER BY chain_id DESC, source LIMIT 1
                """,
                (address, chain_id),
            ).fetchone()
        return Label(*row) if row else None

    def domain_flag(self, domain: str) -> DomainFlag | None:
        """按 host 的父域名逐级匹配;越具体的域名优先。"""
        if self._conn is None:
            return None
        candidates = domain_candidates(domain)
        if not candidates:
            return None
        placeholders = ", ".join("?" for _ in candidates)
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT domain, reason, source FROM domains
                WHERE domain IN ({placeholders})
                ORDER BY length(domain) DESC LIMIT 1
                """,
                tuple(candidates),
            ).fetchone()
        return DomainFlag(*row) if row else None

    def has_domains(self) -> bool:
        if self._conn is None:
            return False
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM domains LIMIT 1").fetchone()
        return bool(row)

    def enrich(self, facts: TxFacts) -> TxFacts:
        """把情报填进 facts;库不可用时把 `intel_loaded` 标成 False(规则据此降级)。"""
        flags: dict[str, str] = {}
        flag_sources: dict[str, str] = {}
        labels: dict[str, str] = {}
        token_flags = dict(facts.token_flags)
        if self._conn is not None:
            for address, _role in counterparties(facts):
                hit = self.flag(address, facts.chain_id)
                if hit:
                    flags[address] = hit.reason
                    flag_sources[address] = hit.source
                label = self.label(address, facts.chain_id)
                if label:
                    labels[address] = label.name
            for token in token_addresses(facts):
                if token in token_flags:
                    continue
                hit_flags = self.token_risk(token, facts.chain_id)
                if hit_flags:
                    token_flags[token] = hit_flags
        origin_updates: dict[str, Any] = {}
        if facts.origin_domain:
            hit = self.domain_flag(facts.origin_domain)
            origin_updates = {
                "origin_flagged": hit is not None,
                "origin_reason": hit.reason if hit else None,
                "origin_source": hit.source if hit else None,
                "origin_intel_loaded": self.has_domains(),
            }
        return facts.model_copy(
            update={
                "address_flags": flags,
                "address_flag_sources": flag_sources,
                "address_labels": labels,
                "token_flags": token_flags,
                "intel_loaded": self._conn is not None,
                "intel_missing": [] if self._conn is not None else ["address_intel"],
                **origin_updates,
            }
        )

    # ── 风险落库:GoPlus 查到的风险不再只留在 TTL 缓存里 ─────────────────
    def remember_flags(self, source: str, flags: list[Flag]) -> None:
        if self._conn is None or not flags:
            return
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO flags "
                "(address, chain_id, reason, source) VALUES (?, ?, ?, ?)",
                [(item.address.lower(), item.chain_id, item.reason, source) for item in flags],
            )

    def remember_domains(self, source: str, domains: list[DomainFlag]) -> None:
        if self._conn is None or not domains:
            return
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO domains (domain, reason, source) VALUES (?, ?, ?)",
                [(item.domain.lower(), item.reason, source) for item in domains],
            )

    def remember_token_risk(self, token: str, chain_id: int, flags: list[str], source: str) -> None:
        if self._conn is None or not flags:
            return
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO token_risks (token, chain_id, flags, source, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    token.lower(),
                    chain_id,
                    json.dumps(flags),
                    source,
                    datetime.now(UTC).isoformat(timespec="seconds"),
                ),
            )

    def token_risk(self, token: str, chain_id: int) -> list[str]:
        if self._conn is None:
            return []
        with self._lock:
            row = self._conn.execute(
                "SELECT flags FROM token_risks WHERE token = ? AND chain_id = ? LIMIT 1",
                (token.lower(), chain_id),
            ).fetchone()
        if not row:
            return []
        try:
            flags = json.loads(row[0])
        except json.JSONDecodeError:
            return []
        return flags if isinstance(flags, list) else []

    # ── 远端查询缓存(GoPlus 等按次计费的来源)─────────────────────────
    def get_remote_check(self, address: str, chain_id: int, source: str) -> tuple[list[str], bool]:
        """返回 (原因列表, 是否仍在有效期内)。没查过就是 ([], False)。"""
        if self._conn is None:
            return [], False
        with self._lock:
            row = self._conn.execute(
                "SELECT reasons, expires_at FROM remote_checks "
                "WHERE address = ? AND chain_id = ? AND source = ?",
                (address.lower(), chain_id, source),
            ).fetchone()
        if not row:
            return [], False
        try:
            reasons = json.loads(row[0])
        except json.JSONDecodeError:
            reasons = []
        try:
            fresh = datetime.fromisoformat(row[1]) > datetime.now(UTC)
        except ValueError:
            fresh = False
        return reasons, fresh

    def put_remote_check(
        self,
        address: str,
        chain_id: int,
        source: str,
        reasons: list[str],
        ttl_seconds: int,
    ) -> None:
        if self._conn is None:
            raise RuntimeError("情报库不可用")
        now = datetime.now(UTC)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO remote_checks
                (address, chain_id, source, reasons, checked_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    address.lower(),
                    chain_id,
                    source,
                    json.dumps(reasons),
                    now.isoformat(timespec="seconds"),
                    (now + timedelta(seconds=ttl_seconds)).isoformat(timespec="seconds"),
                ),
            )

    # ── 统计与元数据 ────────────────────────────────────────────────────
    def stats(self) -> dict[str, Any]:
        if self._conn is None:
            return {
                "available": False,
                "path": self.path,
                "flags": 0,
                "labels": 0,
                "domains": 0,
                "token_risks": 0,
                "sources": [],
            }
        with self._lock:
            flags = self._conn.execute("SELECT COUNT(*) FROM flags").fetchone()[0]
            labels = self._conn.execute("SELECT COUNT(*) FROM labels").fetchone()[0]
            domains = self._conn.execute("SELECT COUNT(*) FROM domains").fetchone()[0]
            token_risks = self._conn.execute("SELECT COUNT(*) FROM token_risks").fetchone()[0]
            rows = self._conn.execute(
                "SELECT source, etag, fetched_at, items FROM meta ORDER BY source"
            ).fetchall()
        return {
            "available": True,
            "path": self.path,
            "flags": flags,
            "labels": labels,
            "domains": domains,
            "token_risks": token_risks,
            "sources": [
                {"source": row[0], "etag": row[1], "fetched_at": row[2], "items": row[3]}
                for row in rows
            ],
        }

    def meta(self, source: str) -> dict[str, Any] | None:
        if self._conn is None:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT source, etag, fetched_at, items FROM meta WHERE source = ?", (source,)
            ).fetchone()
        if not row:
            return None
        return {"source": row[0], "etag": row[1], "fetched_at": row[2], "items": row[3]}

    def set_meta(self, source: str, etag: str | None, items: int) -> None:
        if self._conn is None:
            raise RuntimeError("情报库不可用")
        fetched_at = datetime.now(UTC).isoformat(timespec="seconds")
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO meta (source, etag, fetched_at, items) VALUES (?, ?, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    etag = excluded.etag,
                    fetched_at = excluded.fetched_at,
                    items = excluded.items
                """,
                (source, etag, fetched_at, items),
            )

    # ── 增量同步 ────────────────────────────────────────────────────────
    def sync_source(self, source: str, flags: list[Flag], labels: list[Label]) -> SyncStats:
        """按行对比后只写变化:新增 insert、删除 delete、值变了 replace。"""
        if self._conn is None:
            raise RuntimeError("情报库不可用")

        new_flags = {(item.address, item.chain_id): item.reason for item in flags}
        new_labels = {(item.address, item.chain_id): (item.name, item.label) for item in labels}
        with self._lock, self._conn:
            old_flags = {
                (row[0], row[1]): row[2]
                for row in self._conn.execute(
                    "SELECT address, chain_id, reason FROM flags WHERE source = ?", (source,)
                )
            }
            old_labels = {
                (row[0], row[1]): (row[2], row[3])
                for row in self._conn.execute(
                    "SELECT address, chain_id, name, label FROM labels WHERE source = ?", (source,)
                )
            }

            added, removed, changed = self._apply(
                self._conn,
                "flags",
                source,
                old_flags,
                new_flags,
                ("reason",),
            )
            label_added, label_removed, label_changed = self._apply(
                self._conn,
                "labels",
                source,
                old_labels,
                new_labels,
                ("name", "label"),
            )

        return SyncStats(
            added=added + label_added,
            removed=removed + label_removed,
            changed=changed + label_changed,
            items=len(new_flags) + len(new_labels),
        )

    def sync_domains(self, source: str, domains: list[DomainFlag]) -> SyncStats:
        if self._conn is None:
            raise RuntimeError("情报库不可用")
        new = {item.domain: item.reason for item in domains}
        with self._lock, self._conn:
            old = {
                row[0]: row[1]
                for row in self._conn.execute(
                    "SELECT domain, reason FROM domains WHERE source = ?", (source,)
                )
            }
            added = [key for key in new if key not in old]
            removed = [key for key in old if key not in new]
            changed = [key for key in new if key in old and old[key] != new[key]]
            for key in [*added, *changed]:
                self._conn.execute(
                    "INSERT OR REPLACE INTO domains (domain, reason, source) VALUES (?, ?, ?)",
                    (key, new[key], source),
                )
            for key in removed:
                self._conn.execute(
                    "DELETE FROM domains WHERE domain = ? AND source = ?", (key, source)
                )
        return SyncStats(
            added=len(added), removed=len(removed), changed=len(changed), items=len(new)
        )

    @staticmethod
    def _apply(
        connection: sqlite3.Connection,
        table: str,
        source: str,
        old: dict[tuple[str, int], Any],
        new: dict[tuple[str, int], Any],
        columns: tuple[str, ...],
    ) -> tuple[int, int, int]:
        added = [key for key in new if key not in old]
        removed = [key for key in old if key not in new]
        changed = [key for key in new if key in old and old[key] != new[key]]

        placeholders = ", ".join("?" for _ in columns)
        names = ", ".join(columns)
        for key in [*added, *changed]:
            value = new[key]
            values = value if isinstance(value, tuple) else (value,)
            connection.execute(
                f"INSERT OR REPLACE INTO {table} (address, chain_id, source, {names}) "
                f"VALUES (?, ?, ?, {placeholders})",
                (key[0], key[1], source, *values),
            )
        for key in removed:
            connection.execute(
                f"DELETE FROM {table} WHERE address = ? AND chain_id = ? AND source = ?",
                (key[0], key[1], source),
            )
        return len(added), len(removed), len(changed)
