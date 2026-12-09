"""本地情报库:查询、通配链、enrich、按行增量同步。"""

from pathlib import Path

from did_ai_agent.intel.store import Flag, IntelStore, Label
from did_ai_agent.risk.facts import DecodedCall, TxFacts

TOKEN = "0x1111111111111111111111111111111111111111"
RECIPIENT = "0x2222222222222222222222222222222222222222"
SPENDER = "0x3333333333333333333333333333333333333333"


def store(tmp_path: Path) -> IntelStore:
    return IntelStore.open(tmp_path / "intel.sqlite", create=True)


def facts(**overrides) -> TxFacts:
    values = {
        "tx_hash": "0xabc",
        "chain_id": 1,
        "sender": "0x4444444444444444444444444444444444444444",
        "to": TOKEN,
        "calls": [
            DecodedCall(target=TOKEN, function="transfer", args={"to": RECIPIENT, "amount": "1"})
        ],
    }
    values.update(overrides)
    return TxFacts.model_validate(values)


def test_flag_lookup_prefers_exact_chain_over_wildcard(tmp_path):
    db = store(tmp_path)
    db.sync_source(
        "test",
        [
            Flag(TOKEN, 0, "所有链都标记", "test"),
            Flag(TOKEN, 1, "主网标记", "test"),
        ],
        [],
    )
    assert db.flag(TOKEN, 1).reason == "主网标记"
    assert db.flag(TOKEN, 56).reason == "所有链都标记"
    db.close()


def test_label_lookup_returns_none_when_missing(tmp_path):
    db = store(tmp_path)
    assert db.label(TOKEN, 1) is None
    db.close()


def test_enrich_fills_flags_labels_and_loaded(tmp_path):
    db = store(tmp_path)
    db.sync_source(
        "test",
        [
            Flag(RECIPIENT, 1, "钓鱼收款地址", "test"),
            Flag(SPENDER, 1, "钓鱼 spender", "test"),
        ],
        [
            Label(RECIPIENT, 1, "钓鱼地址", None, "test"),
            Label(TOKEN, 1, "USDC", "stablecoin", "test"),
        ],
    )
    enriched = db.enrich(
        facts(
            calls=[
                DecodedCall(
                    target=TOKEN,
                    function="approve",
                    args={"spender": SPENDER, "amount": "100"},
                ),
                DecodedCall(
                    target=TOKEN,
                    function="transfer",
                    args={"to": RECIPIENT, "amount": "1"},
                ),
            ]
        )
    )
    assert enriched.intel_loaded is True
    assert enriched.address_flags[RECIPIENT] == "钓鱼收款地址"
    assert enriched.address_flag_sources[RECIPIENT] == "test"
    assert enriched.address_flags[SPENDER] == "钓鱼 spender"
    assert enriched.address_labels[TOKEN] == "USDC"
    db.close()


def test_unavailable_store_marks_intel_not_loaded(tmp_path):
    db = IntelStore.open(tmp_path / "missing.sqlite")
    assert db.available is False
    enriched = db.enrich(facts())
    assert enriched.intel_loaded is False
    assert enriched.address_flags == {}


def test_sync_source_is_incremental(tmp_path):
    db = store(tmp_path)
    first = db.sync_source("test", [Flag(TOKEN, 1, "a", "test")], [])
    assert (first.added, first.removed, first.changed) == (1, 0, 0)

    second = db.sync_source("test", [Flag(TOKEN, 1, "a", "test")], [])
    assert (second.added, second.removed, second.changed) == (0, 0, 0)

    third = db.sync_source("test", [Flag(TOKEN, 1, "b", "test")], [])
    assert (third.added, third.removed, third.changed) == (0, 0, 1)

    fourth = db.sync_source("test", [], [])
    assert (fourth.added, fourth.removed, fourth.changed) == (0, 1, 0)
    assert db.flag(TOKEN, 1) is None
    db.close()
