"""公共端点取证:用假的 HTTP client 验证 JSON-RPC、解码、元数据与降级。"""

import pytest
from fastapi.testclient import TestClient

from did_ai_agent.app import app, build_runtime
from did_ai_agent.config import Settings
from did_ai_agent.risk import analyze
from did_ai_agent.risk.abi import decode_input
from did_ai_agent.risk.chains import KNOWN_CHAINS
from did_ai_agent.risk.rpc import RpcSource
from did_ai_agent.risk.schema import UnsignedTx
from did_ai_agent.risk.source import (
    SourceUnavailable,
    TxNotFound,
    UnsupportedChain,
    build_fact_source,
)

TOKEN = "0x1111111111111111111111111111111111111111"
SPENDER = "0x2222222222222222222222222222222222222222"
USER = "0x3333333333333333333333333333333333333333"
EOA = "0x9999999999999999999999999999999999999999"
TX = "0x" + "ab" * 32
MAX_UINT = 2**256 - 1


class Response:
    def __init__(self, payload=None, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class FakeClient:
    """按 method / address 回包;记录调用,便于断言请求内容。"""

    def __init__(self, rpc: dict | None = None, metadata: dict | None = None) -> None:
        self._rpc = rpc or {}
        self._metadata = metadata or {}
        self.rpc_calls: list[dict] = []
        self.post_urls: list[str] = []

    def post(self, url, json):  # noqa: A002 - 对齐 httpx 的参数名
        self.rpc_calls.append(json)
        self.post_urls.append(url)
        value = self._rpc.get(json["method"])
        if isinstance(value, Exception):
            raise value
        return Response({"jsonrpc": "2.0", "id": 1, "result": value})

    def get(self, url):
        address = url.split("?", 1)[0].rsplit("/", 1)[-1]
        return self._metadata.get(address, Response(status=404))


def word(value: int) -> str:
    return format(value, "x").rjust(64, "0")


def approve_input(amount: int = MAX_UINT, spender: str = SPENDER) -> str:
    return "0x095ea7b3" + spender[2:].rjust(64, "0") + word(amount)


def rpc_client(*, code="0x6080", verified=False, status="0x1", to=TOKEN, data=None):
    return FakeClient(
        rpc={
            "eth_getTransactionByHash": {
                "hash": TX,
                "from": USER,
                "to": to,
                "value": "0x0",
                "input": data if data is not None else approve_input(),
            },
            "eth_getTransactionReceipt": {"status": status},
            "eth_getCode": code,
        },
        metadata={
            TOKEN: Response({"is_verified": verified, "name": "Fake USDC"}),
            SPENDER: Response({"is_verified": False, "name": "Unknown Spender"}),
        },
    )


def source(client, chain_ids=(1,)) -> RpcSource:
    return RpcSource(
        {chain_id: KNOWN_CHAINS[chain_id] for chain_id in chain_ids},
        client=client,
    )


def test_decode_approve_selector_and_uint256():
    selector, function, args = decode_input(approve_input(12345))
    assert selector == "0x095ea7b3"
    assert function == "approve"
    assert args == {"spender": SPENDER, "amount": "12345"}


def test_decode_unknown_selector_keeps_selector_only():
    selector, function, args = decode_input("0xdeadbeef" + "00" * 32)
    assert selector == "0xdeadbeef"
    assert function is None
    assert args == {}


def test_rpc_source_builds_facts_that_fire_the_rule():
    facts = source(rpc_client()).fetch(TX, 1)
    assert facts.tx_hash == TX
    assert facts.sender == USER
    assert facts.calls[0].function == "approve"
    assert facts.contracts[TOKEN].is_contract is True
    assert facts.contracts[TOKEN].verified is False
    assert facts.simulation is None

    report = analyze(facts)
    assert report.verdict.level == "high"
    assert report.findings[0].rule_id == "unlimited-approval-unverified"


def test_eoa_target_is_not_treated_as_unverified_contract():
    client = FakeClient(
        rpc={
            "eth_getTransactionByHash": {
                "hash": TX,
                "from": USER,
                "to": EOA,
                "value": "0x0",
                "input": "0x",
            },
            "eth_getTransactionReceipt": {"status": "0x1"},
            "eth_getCode": "0x",
        }
    )
    facts = source(client).fetch(TX, 1)
    assert facts.contracts[EOA].is_contract is False
    report = analyze(facts)
    assert [finding.rule_id for finding in report.findings] == []
    # 只缺模拟,所以是 unknown,不是 medium
    assert report.verdict.level == "unknown"
    assert report.meta.missing == ["simulation"]


def test_failed_receipt_reports_info():
    facts = source(rpc_client(status="0x0")).fetch(TX, 1)
    assert facts.status == "failed"
    assert analyze(facts).verdict.level == "info"


def test_missing_transaction_raises_not_found():
    client = FakeClient(rpc={"eth_getTransactionByHash": None})
    with pytest.raises(TxNotFound):
        source(client).fetch(TX, 1)


def test_rpc_http_error_is_unavailable_not_empty_result():
    class Limited(FakeClient):
        def post(self, url, json):  # noqa: A002
            return Response(status=429)

    with pytest.raises(SourceUnavailable):
        source(Limited()).fetch(TX, 1)


def test_metadata_failure_degrades_to_unknown():
    client = FakeClient(
        rpc={
            "eth_getTransactionByHash": {
                "hash": TX,
                "from": USER,
                "to": TOKEN,
                "value": "0x0",
                "input": approve_input(),
            },
            "eth_getTransactionReceipt": {"status": "0x1"},
            "eth_getCode": "0x6080",
        },
        metadata={TOKEN: Response(status=500)},
    )
    facts = source(client).fetch(TX, 1)
    report = analyze(facts)
    assert report.verdict.level == "unknown"
    assert "contract_verification" in report.meta.missing


def test_other_chain_is_rejected_when_not_enabled():
    with pytest.raises(UnsupportedChain):
        source(rpc_client()).fetch(TX, 56)


def test_enabled_chain_uses_its_own_rpc_and_degrades_without_metadata():
    client = FakeClient(
        rpc={
            "eth_getTransactionByHash": {
                "hash": TX,
                "from": USER,
                "to": TOKEN,
                "value": "0x0",
                "input": approve_input(),
            },
            "eth_getTransactionReceipt": {"status": "0x1"},
            "eth_getCode": "0x6080",
        }
    )
    facts = source(client, chain_ids=(1, 56)).fetch(TX, 56)
    assert client.post_urls[0] == KNOWN_CHAINS[56].rpc_url
    assert facts.chain_id == 56
    # Sourcify 404 = 这条链上确实没有验证记录,不是"查不到"
    assert facts.contracts[TOKEN].verified is False

    report = analyze(facts)
    assert report.verdict.level == "high"
    assert "contract_verification" not in report.meta.missing
    assert report.meta.tool_versions["metadata"] == "sourcify.dev"


def test_build_fact_source_selects_rpc():
    built = build_fact_source(Settings(planner="fake", model="", risk_source="rpc"))
    assert isinstance(built, RpcSource)


def test_endpoint_returns_rpc_report():
    previous = app.state.runtime
    runtime = build_runtime(Settings(planner="fake", model="", checkpoint_backend="memory"))
    runtime.fact_source = source(rpc_client())
    app.state.runtime = runtime
    try:
        resp = TestClient(app).post("/risk/analyze", json={"tx_hash": TX})
    finally:
        app.state.runtime = previous
    assert resp.status_code == 200
    body = resp.json()
    assert body["verdict"]["level"] == "high"
    assert body["meta"]["tool_versions"]["rpc"] == "ethereum-rpc.publicnode.com"


def test_sourcify_metadata_marks_verified():
    client = FakeClient(
        rpc={"eth_getCode": "0x6080"},
        metadata={
            TOKEN: Response({"match": "exact_match", "compilation": {"name": "WBNB"}, "abi": []})
        },
    )
    src = source(client, chain_ids=(56,))
    facts = src.fetch_unsigned(
        56,
        UnsignedTx.model_validate({"from": USER, "to": TOKEN, "data": approve_input()}),
    )
    assert facts.contracts[TOKEN].verified is True
    assert facts.contracts[TOKEN].name == "WBNB"
    assert facts.tool_versions["metadata"] == "sourcify.dev"


def test_sourcify_404_means_not_verified():
    client = FakeClient(rpc={"eth_getCode": "0x6080"}, metadata={})
    src = source(client, chain_ids=(56,))
    facts = src.fetch_unsigned(
        56,
        UnsignedTx.model_validate({"from": USER, "to": TOKEN, "data": approve_input()}),
    )
    assert facts.contracts[TOKEN].verified is False
