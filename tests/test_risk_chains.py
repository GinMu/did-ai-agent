"""链注册表:启用哪些链、怎么覆盖 RPC/元数据、非法配置要启动即报错。"""

import json

import pytest

from did_ai_agent.config import Settings
from did_ai_agent.risk.chains import KNOWN_CHAINS, build_chains, describe, get_chain
from did_ai_agent.risk.source import UnsupportedChain


def settings(**overrides) -> Settings:
    values = {"planner": "fake", "model": ""}
    values.update(overrides)
    return Settings(**values)


def test_default_enables_mainnet_only():
    chains = build_chains(settings())
    assert list(chains) == [1]
    assert chains[1].name == "Ethereum"


def test_multiple_chains_can_be_enabled():
    chains = build_chains(settings(risk_chains="1, 56,137"))
    assert sorted(chains) == [1, 56, 137]
    assert chains[56].native_symbol == "BNB"


def test_unknown_chain_without_override_fails_at_startup():
    with pytest.raises(ValueError, match="未知的 chain id"):
        build_chains(settings(risk_chains="1,999999"))


def test_empty_chain_list_is_rejected():
    with pytest.raises(ValueError, match="不能为空"):
        build_chains(settings(risk_chains=" , "))


def test_override_changes_rpc_and_metadata():
    override = json.dumps(
        {"56": {"rpc_url": "https://bsc.internal", "metadata_url": "https://meta.internal"}}
    )
    chains = build_chains(settings(risk_chains="56", risk_chain_overrides=override))
    assert chains[56].rpc_url == "https://bsc.internal"
    assert chains[56].metadata_url == "https://meta.internal"


def test_override_can_add_a_custom_chain():
    override = json.dumps(
        {"31337": {"name": "Local", "rpc_url": "http://127.0.0.1:8545", "native_symbol": "ETH"}}
    )
    chains = build_chains(settings(risk_chains="31337", risk_chain_overrides=override))
    assert chains[31337].name == "Local"


def test_override_does_not_enable_a_chain_by_itself():
    override = json.dumps({"56": {"rpc_url": "https://bsc.internal"}})
    chains = build_chains(settings(risk_chains="1", risk_chain_overrides=override))
    assert sorted(chains) == [1]


def test_override_rejects_unknown_fields():
    override = json.dumps({"56": {"rpc_url": "https://bsc.internal", "typo": 1}})
    with pytest.raises(ValueError, match="覆盖字段未知"):
        build_chains(settings(risk_chains="56", risk_chain_overrides=override))


def test_bad_override_json_is_rejected():
    with pytest.raises(ValueError, match="不是合法 JSON"):
        build_chains(settings(risk_chain_overrides="{oops"))


def test_get_chain_rejects_disabled_chain():
    chains = build_chains(settings())
    with pytest.raises(UnsupportedChain):
        get_chain(chains, 56)


def test_describe_flags_metadata_availability():
    chains = build_chains(settings(risk_chains="1,56"))
    described = {item["chain_id"]: item for item in describe(chains)}
    assert described[1]["has_metadata"] is True
    assert described[56]["has_metadata"] is True
    assert KNOWN_CHAINS[56].metadata_kind == "sourcify"
    assert KNOWN_CHAINS[137].native_symbol == "POL"


def test_override_infers_metadata_kind():
    chains = build_chains(
        settings(
            risk_chains="56",
            risk_chain_overrides=('{"56": {"metadata_url": "https://my.blockscout.example"}}'),
        )
    )
    assert chains[56].metadata_kind == "blockscout"

    chains = build_chains(
        settings(
            risk_chains="56",
            risk_chain_overrides=('{"56": {"metadata_url": "https://sourcify.dev/server"}}'),
        )
    )
    assert chains[56].metadata_kind == "sourcify"
