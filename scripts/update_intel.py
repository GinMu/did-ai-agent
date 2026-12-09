"""增量更新本地地址情报库(ScamSniffer 地址库 + eth-labels)。

    uv run python scripts/update_intel.py                # 用配置里的 DB
    uv run python scripts/update_intel.py --db /tmp/intel.sqlite --force
    uv run python scripts/update_intel.py --source eth-labels

第一次会全量写入;之后按 ETag 条件请求,304 就直接跳过,200 时只写变化的行。
"""

from __future__ import annotations

import argparse
import sys

import httpx

from did_ai_agent.config import get_settings
from did_ai_agent.intel import SOURCES, IntelStore, UpdateError, update_source


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="增量更新地址情报库")
    parser.add_argument("--db", default="", help="SQLite 路径,默认取 DID_AI_INTEL_DB")
    parser.add_argument("--force", action="store_true", help="忽略 ETag,强制重新拉取")
    parser.add_argument("--source", default="", help="只更新名字含该子串的来源")
    args = parser.parse_args(argv)

    db = args.db or get_settings().intel_db
    store = IntelStore.open(db, create=True)
    selected = [spec for spec in SOURCES if args.source in spec.name]
    if not selected:
        print(f"没有匹配的来源:{args.source!r}", file=sys.stderr)
        return 2

    failed = 0
    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        for spec in selected:
            try:
                result = update_source(store, spec, client, force=args.force)
            except UpdateError as exc:
                failed += 1
                print(f"FAIL  {spec.name}: {exc}", file=sys.stderr)
                continue
            print(
                f"{result.status:<12} {spec.name:<28} "
                f"added={result.added} removed={result.removed} "
                f"changed={result.changed} total={result.items}"
            )

    stats = store.stats()
    print(
        f"\ndb={stats['path']} flags={stats['flags']} labels={stats['labels']} "
        f"domains={stats['domains']}"
    )
    store.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
