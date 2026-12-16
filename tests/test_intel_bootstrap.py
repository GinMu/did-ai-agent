"""容器启动时的情报库自动初始化判断。"""

from did_ai_agent.intel import IntelStore
from did_ai_agent.intel.bootstrap import needs_update, run_update
from did_ai_agent.intel.store import DomainFlag, Flag, Label


def test_empty_store_needs_update():
    assert needs_update(IntelStore.empty()) is True


def test_partial_store_needs_update(tmp_path):
    store = IntelStore.open(tmp_path / "intel.sqlite", create=True)
    assert needs_update(store) is True

    store.sync_source(
        "test",
        [Flag("0x" + "11" * 20, 1, "x", "test")],
        [Label("0x" + "11" * 20, 1, "x", None, "test")],
    )
    assert needs_update(store) is True  # domains 还空着

    store.sync_domains("test", [DomainFlag("example.com", "x", "test")])
    assert needs_update(store) is False
    store.close()


def test_run_update_uses_script_and_db():
    class Result:
        returncode = 0

    calls = []

    def runner(args, check):
        calls.append((args, check))
        return Result()

    assert run_update("/tmp/intel.sqlite", runner=runner) == 0
    args, check = calls[0]
    assert check is False
    assert args[1].endswith("scripts/update_intel.py")
    assert args[-2:] == ["--db", "/tmp/intel.sqlite"]
