"""容器启动时的情报库初始化:空库/缺源时自动跑一次 update_intel.py。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

from .store import IntelStore

REQUIRED_STATS = ("flags", "labels", "domains")


def needs_update(store: IntelStore) -> bool:
    if not store.available:
        return True
    try:
        stats = store.stats()
    except Exception:  # noqa: BLE001 - 坏库/半初始化库都按需要更新处理
        return True
    return any(int(stats.get(key, 0)) == 0 for key in REQUIRED_STATS)


def update_script() -> Path:
    return Path(__file__).resolve().parents[3] / "scripts" / "update_intel.py"


def run_update(db: str, runner: Any = subprocess.run) -> int:
    result = runner([sys.executable, str(update_script()), "--db", db], check=False)
    return int(result.returncode)


def main() -> int:
    from ..config import get_settings

    settings = get_settings()
    store = IntelStore.open(settings.intel_db, create=False)
    try:
        if not needs_update(store):
            print("intel: already initialized")
            return 0
    finally:
        store.close()

    print("intel: empty or incomplete, running scripts/update_intel.py")
    code = run_update(settings.intel_db)
    if code != 0:
        print(
            f"intel: update failed (exit {code}); starting with degraded intel",
            file=sys.stderr,
        )
    # 更新失败不阻止服务启动:情报规则会按现有数据降级
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
