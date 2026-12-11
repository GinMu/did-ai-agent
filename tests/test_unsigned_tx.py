"""unsignedTx:没有回执/日志,只靠 calldata + 当前链上状态出报告。"""

from pathlib import Path

from fastapi.testclient import TestClient

from did_ai_agent.app import app, build_runtime
from did_ai_agent.config import Settings
from did_ai_agent.intel import IntelStore
from did_ai_agent.intel.store import DomainFlag, Flag
from did_ai_agent.risk import TxFacts, UnsignedTx, analyze
from did_ai_agent.risk.abi import encode_call
from did_ai_agent.risk.chains import KNOWN_CHAINS
from did_ai_agent.risk.rpc import RpcSource

TOKEN = "0x1111111111111111111111111111111111111111"
SPENDER = "0x2222222222222222222222222222222222222222"
SENDER = "0x3333333333333333333333333333333333333333"
OPERATOR = "0x4444444444444444444444444444444444444444"
MAX_UINT = 2**256 - 1

SET_APPROVAL_ABI = [
    {
        "type": "function",
        "name": "setApprovalForAll",
        "inputs": [
            {"name": "operator", "type": "address"},
            {"name": "approved", "type": "bool"},
        ],
        "outputs": [],
    }
]
PERMIT_ABI = [
    {
        "type": "function",
        "name": "permit",
        "inputs": [
            {"name": "owner", "type": "address"},
            {"name": "spender", "type": "address"},
            {"name": "value", "type": "uint256"},
            {"name": "deadline", "type": "uint256"},
            {"name": "v", "type": "uint8"},
            {"name": "r", "type": "bytes32"},
            {"name": "s", "type": "bytes32"},
        ],
        "outputs": [],
    }
]


class Response:
    def __init__(self, payload=None, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, metadata=None, codes=None, allowance=MAX_UINT):
        self._metadata = metadata or {}
        self._codes = {key.lower(): value for key, value in (codes or {}).items()}
        self._allowance = allowance

    def post(self, url, json):  # noqa: A002
        method = json["method"]
        if method == "eth_getCode":
            address = str(json["params"][0]).lower()
            return Response(
                {"jsonrpc": "2.0", "id": 1, "result": self._codes.get(address, "0x6080")}
            )
        if method == "eth_call":
            return Response(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": "0x" + format(self._allowance, "x").rjust(64, "0"),
                }
            )
        return Response({"jsonrpc": "2.0", "id": 1, "result": None})

    def get(self, url, params=None):
        address = url.rsplit("/", 1)[-1].lower()
        return self._metadata.get(address, Response(status=404))


def source(client) -> RpcSource:
    return RpcSource({1: KNOWN_CHAINS[1]}, client=client)


def unsigned(data: str, to: str = TOKEN) -> UnsignedTx:
    return UnsignedTx.model_validate({"from": SENDER, "to": to, "value": "0x0", "data": data})


def approve_input(amount: int = MAX_UINT) -> str:
    return encode_call("approve(address,uint256)", ["address", "uint256"], [SPENDER, amount])


def test_unsigned_approve_to_unverified_is_high():
    client = FakeClient(
        metadata={
            TOKEN: Response({"is_verified": False, "name": "Fake"}),
            SPENDER: Response({"is_verified": False, "name": "Unknown Spender"}),
        }
    )
    facts = source(client).fetch_unsigned(1, unsigned(approve_input()))

    assert facts.status == "unsigned"
    assert facts.tx_hash is None
    assert facts.calls[0].function == "approve"
    assert facts.approvals[0].source == "calldata"
    assert facts.approvals[0].current_allowance == str(MAX_UINT)

    report = analyze(facts)
    assert report.tx_hash is None
    assert report.verdict.level == "high"


def test_unsigned_operator_to_eoa_is_high():
    data = encode_call("setApprovalForAll(address,bool)", ["address", "bool"], [OPERATOR, True])
    client = FakeClient(
        metadata={TOKEN: Response({"is_verified": True, "name": "NFT", "abi": SET_APPROVAL_ABI})},
        codes={OPERATOR: "0x"},
    )
    facts = source(client).fetch_unsigned(1, unsigned(data))
    assert facts.operator_approvals[0].operator_is_contract is False
    assert any(finding.rule_id == "operator-approval-eoa" for finding in analyze(facts).findings)


def test_unsigned_permit_is_high():
    data = encode_call(
        "permit(address,address,uint256,uint256,uint8,bytes32,bytes32)",
        ["address", "address", "uint256", "uint256", "uint8", "bytes32", "bytes32"],
        [SENDER, SPENDER, MAX_UINT, 0, 0, b"\x00" * 32, b"\x00" * 32],
    )
    client = FakeClient(
        metadata={TOKEN: Response({"is_verified": True, "name": "USDC", "abi": PERMIT_ABI})}
    )
    facts = source(client).fetch_unsigned(1, unsigned(data))
    assert facts.approvals[0].source == "permit"
    assert any(finding.rule_id == "unlimited-permit" for finding in analyze(facts).findings)


def test_decimal_value_is_normalised():
    facts = source(FakeClient()).fetch_unsigned(
        1, UnsignedTx.model_validate({"from": SENDER, "to": TOKEN, "value": "1000", "data": "0x"})
    )
    assert facts.value_wei == "1000"


def _runtime(tmp_path: Path, **overrides):
    values = {
        "planner": "fake",
        "model": "",
        "checkpoint_backend": "memory",
        "intel_db": str(tmp_path / "intel.sqlite"),
    }
    values.update(overrides)
    return build_runtime(Settings(**values))


def test_api_accepts_unsigned_tx(tmp_path):
    runtime = _runtime(tmp_path, risk_source="rpc")
    runtime.fact_source = source(
        FakeClient(
            metadata={
                TOKEN: Response({"is_verified": False, "name": "Fake"}),
                SPENDER: Response({"is_verified": False, "name": "Unknown Spender"}),
            }
        )
    )
    previous = app.state.runtime
    app.state.runtime = runtime
    try:
        body = (
            TestClient(app)
            .post(
                "/risk/analyze",
                json={
                    "chain_id": 1,
                    "unsigned_tx": {"from": SENDER, "to": TOKEN, "data": approve_input()},
                },
            )
            .json()
        )
    finally:
        app.state.runtime = previous

    assert body["tx_hash"] is None
    assert body["verdict"]["level"] == "high"
    assert body["findings"][0]["rule_id"] == "unlimited-approval-unverified"


def test_unsigned_transfer_to_sanctioned_recipient_is_critical(tmp_path):
    recipient = "0x7777777777777777777777777777777777777777"
    db = IntelStore.open(tmp_path / "intel.sqlite", create=True)
    db.sync_source(
        "ofac-sanctions",
        [Flag(recipient, 0, "OFAC 制裁名单", "ofac-sanctions")],
        [],
    )
    db.close()

    runtime = _runtime(tmp_path, risk_source="rpc")
    runtime.fact_source = source(
        FakeClient(metadata={TOKEN: Response({"is_verified": True, "name": "USDC"})})
    )
    data = encode_call("transfer(address,uint256)", ["address", "uint256"], [recipient, 1])
    previous = app.state.runtime
    app.state.runtime = runtime
    try:
        body = (
            TestClient(app)
            .post(
                "/risk/analyze",
                json={
                    "chain_id": 1,
                    "unsigned_tx": {"from": SENDER, "to": TOKEN, "data": data},
                },
            )
            .json()
        )
    finally:
        app.state.runtime = previous

    assert body["verdict"]["level"] == "critical"
    finding = body["findings"][0]
    assert finding["rule_id"] == "sanctioned-address"
    assert finding["evidence"]["role"] == "recipient"


def test_request_requires_exactly_one_source(tmp_path):
    runtime = _runtime(tmp_path)
    previous = app.state.runtime
    app.state.runtime = runtime
    client = TestClient(app)
    try:
        both = client.post(
            "/risk/analyze",
            json={"tx_hash": "0xabc", "unsigned_tx": {"from": SENDER}},
        )
        neither = client.post("/risk/analyze", json={"chain_id": 1})
    finally:
        app.state.runtime = previous
    assert both.status_code == 422
    assert neither.status_code == 422


def test_unsigned_needs_rpc_source(tmp_path):
    runtime = _runtime(tmp_path, risk_source="fixture")
    previous = app.state.runtime
    app.state.runtime = runtime
    try:
        resp = TestClient(app).post(
            "/risk/analyze",
            json={"unsigned_tx": {"from": SENDER, "to": TOKEN, "data": "0x"}},
        )
    finally:
        app.state.runtime = previous
    assert resp.status_code == 400
    assert resp.json()["error_code"] == "unsigned_requires_rpc"


def test_unsigned_on_bsc_with_phishing_origin(tmp_path):
    db = IntelStore.open(tmp_path / "intel.sqlite", create=True)
    db.sync_domains(
        "scamsniffer-domains",
        [DomainFlag("claim-paws.community", "ScamSniffer 钓鱼域名库", "scamsniffer-domains")],
    )
    db.close()

    runtime = _runtime(tmp_path, risk_source="rpc", risk_chains="1,56")
    runtime.fact_source = RpcSource(
        {1: KNOWN_CHAINS[1], 56: KNOWN_CHAINS[56]},
        client=FakeClient(
            metadata={
                TOKEN: Response({"is_verified": False, "name": "Fake"}),
                SPENDER: Response({"is_verified": False, "name": "Spender"}),
            }
        ),
    )
    previous = app.state.runtime
    app.state.runtime = runtime
    try:
        body = (
            TestClient(app)
            .post(
                "/risk/analyze",
                json={
                    "chain_id": 56,
                    "origin": "https://claim-paws.community/claim",
                    "unsigned_tx": {"from": SENDER, "to": TOKEN, "data": approve_input()},
                },
            )
            .json()
        )
    finally:
        app.state.runtime = previous

    assert body["chain_id"] == 56
    assert body["verdict"]["level"] == "critical"
    assert body["findings"][0]["rule_id"] == "phishing-origin"


PERMIT2 = "0x000000000022D473030F116dDEE9F6B43aC78BA3"
MAX_UINT160 = 2**160 - 1


def permit2_input(amount: int, spender: str = SPENDER) -> str:
    return encode_call(
        "approve(address,address,uint160,uint48)",
        ["address", "address", "uint160", "uint48"],
        [TOKEN, spender, amount, 0],
    )


def test_permit2_unlimited_approval_is_high():
    client = FakeClient(
        metadata={
            TOKEN: Response({"is_verified": True, "name": "USDC"}),
            PERMIT2.lower(): Response({"is_verified": True, "name": "Permit2"}),
        },
        codes={SPENDER: "0x"},
    )
    facts = source(client).fetch_unsigned(1, unsigned(permit2_input(MAX_UINT160), to=PERMIT2))
    approval = facts.approvals[0]
    assert approval.source == "permit2"
    assert approval.token == TOKEN
    assert approval.amount == str(MAX_UINT160)

    facts = TxFacts.model_validate(
        {
            **facts.model_dump(),
            "simulation": {
                "succeeded": True,
                "asset_changes": [],
                "portfolio_value_usd": 100.0,
            },
        }
    )
    report = analyze(facts)
    assert report.verdict.level == "high"
    assert report.findings[0].rule_id == "unlimited-approval-eoa"


def test_permit2_finite_approval_is_plain():
    client = FakeClient(
        metadata={
            TOKEN: Response({"is_verified": True, "name": "USDC"}),
            PERMIT2.lower(): Response({"is_verified": True, "name": "Permit2"}),
        },
        codes={SPENDER: "0x"},
    )
    facts = source(client).fetch_unsigned(1, unsigned(permit2_input(1000), to=PERMIT2))
    facts = TxFacts.model_validate(
        {
            **facts.model_dump(),
            "simulation": {
                "succeeded": True,
                "asset_changes": [],
                "portfolio_value_usd": 100.0,
            },
        }
    )
    report = analyze(facts)
    assert report.findings == []
    assert report.verdict.level == "info"
