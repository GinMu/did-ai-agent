"""ABI / 4byte 解码、代理实现 ABI、日志里的授权与 allowance 查询。"""

from did_ai_agent.risk import analyze
from did_ai_agent.risk.abi import decode_input, encode_call
from did_ai_agent.risk.chains import KNOWN_CHAINS
from did_ai_agent.risk.rpc import APPROVAL_TOPIC, RpcSource

TOKEN = "0x1111111111111111111111111111111111111111"
PROXY = "0x2222222222222222222222222222222222222222"
IMPL = "0x3333333333333333333333333333333333333333"
SPENDER = "0x4444444444444444444444444444444444444444"
SENDER = "0x5555555555555555555555555555555555555555"
OTHER = "0x6666666666666666666666666666666666666666"
MAX_UINT = 2**256 - 1
TX = "0x" + "ab" * 32

MINT_ABI = [
    {
        "type": "function",
        "name": "mint",
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "amount", "type": "uint256"},
        ],
        "outputs": [],
    }
]
APPROVE_ABI = [
    {
        "type": "function",
        "name": "approve",
        "inputs": [
            {"name": "spender", "type": "address"},
            {"name": "amount", "type": "uint256"},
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
    def __init__(self, rpc=None, metadata=None, codes=None):
        self._rpc = rpc or {}
        self._metadata = metadata or {}
        self._codes = {address.lower(): code for address, code in (codes or {}).items()}
        self.meta_gets: list[str] = []

    def post(self, url, json):  # noqa: A002
        method = json["method"]
        if method == "eth_getCode":
            address = str(json["params"][0]).lower()
            value = self._codes.get(address, self._rpc.get("eth_getCode"))
        else:
            value = self._rpc.get(method)
        return Response({"jsonrpc": "2.0", "id": 1, "result": value})

    def get(self, url, params=None):
        address = url.rsplit("/", 1)[-1].lower()
        self.meta_gets.append(address)
        return self._metadata.get(address, Response(status=404))


class FakeFourByte:
    def __init__(self, signature=None):
        self.signature = signature
        self.lookups: list[str] = []

    def lookup(self, selector):
        self.lookups.append(selector)
        return self.signature


def source(client, fourbyte=None) -> RpcSource:
    return RpcSource({1: KNOWN_CHAINS[1]}, client=client, fourbyte=fourbyte)


def tx(*, to=TOKEN, data="0x", logs=None):
    return {
        "eth_getTransactionByHash": {
            "from": SENDER,
            "to": to,
            "value": "0x0",
            "input": data,
        },
        "eth_getTransactionReceipt": {"status": "0x1", "logs": logs or []},
        "eth_getCode": "0x6080",
    }


def approval_log(owner: str, spender: str, amount: int, token: str = TOKEN) -> dict:
    return {
        "address": token,
        "topics": [
            APPROVAL_TOPIC,
            "0x" + "0" * 24 + owner[2:].lower(),
            "0x" + "0" * 24 + spender[2:].lower(),
        ],
        "data": "0x" + format(amount, "x").rjust(64, "0"),
    }


def allowance_hex(amount: int = MAX_UINT) -> str:
    return "0x" + format(amount, "x").rjust(64, "0")


def test_non_builtin_function_is_decoded_from_abi():
    data = encode_call("mint(address,uint256)", ["address", "uint256"], [SPENDER, 7])
    client = FakeClient(
        rpc=tx(data=data),
        metadata={TOKEN: Response({"is_verified": True, "name": "Token", "abi": MINT_ABI})},
    )
    facts = source(client).fetch(TX, 1)
    assert facts.calls[0].function == "mint"
    assert facts.calls[0].args == {"to": SPENDER, "amount": 7}


def test_proxy_abi_is_merged_from_implementation():
    data = encode_call("mint(address,uint256)", ["address", "uint256"], [SPENDER, 9])
    client = FakeClient(
        rpc=tx(to=PROXY, data=data),
        metadata={
            PROXY: Response(
                {
                    "is_verified": True,
                    "name": "Proxy",
                    "abi": [{"type": "function", "name": "upgradeTo", "inputs": []}],
                    "implementations": [{"address_hash": IMPL}],
                }
            ),
            IMPL: Response({"is_verified": True, "name": "Impl", "abi": MINT_ABI}),
        },
    )
    facts = source(client).fetch(TX, 1)
    assert facts.calls[0].function == "mint"
    assert IMPL in client.meta_gets


def test_unknown_selector_falls_back_to_4byte():
    fourbyte = FakeFourByte("frobnicate(uint256)")
    client = FakeClient(rpc=tx(data="0x12345678" + "00" * 32))
    facts = source(client, fourbyte=fourbyte).fetch(TX, 1)
    assert facts.calls[0].function == "frobnicate"
    assert facts.calls[0].args == {}
    assert fourbyte.lookups == ["0x12345678"]


def test_log_approval_is_extracted_with_current_allowance():
    client = FakeClient(
        rpc={
            **tx(logs=[approval_log(SENDER, SPENDER, MAX_UINT)]),
            "eth_call": allowance_hex(),
        },
        metadata={
            TOKEN: Response({"is_verified": False, "name": "Fake Token"}),
            SPENDER: Response({"is_verified": False, "name": "Unknown Spender"}),
        },
    )
    facts = source(client).fetch(TX, 1)

    assert len(facts.approvals) == 1
    approval = facts.approvals[0]
    assert approval.source == "log"
    assert approval.spender == SPENDER
    assert approval.current_allowance == str(MAX_UINT)

    report = analyze(facts)
    assert report.verdict.level == "high"
    finding = report.findings[0]
    assert finding.rule_id == "unlimited-approval-unverified"
    assert finding.evidence["source"] == "log"
    assert finding.evidence["currentAllowance"] == str(MAX_UINT)


def test_approval_for_another_owner_is_ignored():
    client = FakeClient(
        rpc={**tx(logs=[approval_log(OTHER, SPENDER, MAX_UINT)]), "eth_call": allowance_hex()}
    )
    facts = source(client).fetch(TX, 1)
    assert facts.approvals == []


def test_calldata_approval_also_gets_current_allowance():
    data = encode_call("approve(address,uint256)", ["address", "uint256"], [SPENDER, MAX_UINT])
    client = FakeClient(
        rpc={**tx(data=data), "eth_call": allowance_hex()},
        metadata={TOKEN: Response({"is_verified": True, "name": "Token", "abi": APPROVE_ABI})},
    )
    facts = source(client).fetch(TX, 1)
    assert facts.approvals[0].source == "calldata"
    assert facts.approvals[0].current_allowance == str(MAX_UINT)


def test_allowance_failure_degrades_to_none():
    client = FakeClient(
        rpc=tx(
            data=encode_call(
                "approve(address,uint256)", ["address", "uint256"], [SPENDER, MAX_UINT]
            )
        )
    )
    facts = source(client).fetch(TX, 1)
    assert facts.approvals[0].current_allowance is None


APPROVE_ABI_UNDERSCORE = [
    {
        "type": "function",
        "name": "approve",
        "inputs": [
            {"name": "_spender", "type": "address"},
            {"name": "_value", "type": "uint256"},
        ],
        "outputs": [],
    }
]


def test_calldata_approval_with_underscore_abi_names():
    data = encode_call("approve(address,uint256)", ["address", "uint256"], [SPENDER, MAX_UINT])
    client = FakeClient(
        rpc={**tx(data=data), "eth_call": allowance_hex()},
        metadata={
            TOKEN: Response({"is_verified": False, "name": "Token", "abi": APPROVE_ABI_UNDERSCORE}),
            SPENDER: Response({"is_verified": False, "name": "Unknown Spender"}),
        },
    )
    facts = source(client).fetch(TX, 1)
    assert len(facts.approvals) == 1
    assert facts.approvals[0].spender == SPENDER
    assert facts.approvals[0].amount == str(MAX_UINT)
    assert analyze(facts).verdict.level == "high"


OPERATOR = "0x7777777777777777777777777777777777777777"
MARKET = "0x8888888888888888888888888888888888888888"
APPROVAL_FOR_ALL_TOPIC = "0x17307eab39ab6107e8899845ad3d59bd9653f200f220920489ca2b5937696c31"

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
DAI_PERMIT_ABI = [
    {
        "type": "function",
        "name": "permit",
        "inputs": [
            {"name": "holder", "type": "address"},
            {"name": "spender", "type": "address"},
            {"name": "nonce", "type": "uint256"},
            {"name": "expiry", "type": "uint256"},
            {"name": "allowed", "type": "bool"},
            {"name": "v", "type": "uint8"},
            {"name": "r", "type": "bytes32"},
            {"name": "s", "type": "bytes32"},
        ],
        "outputs": [],
    }
]


def operator_log(owner: str, operator: str, token: str = TOKEN) -> dict:
    return {
        "address": token,
        "topics": [
            APPROVAL_FOR_ALL_TOPIC,
            "0x" + "0" * 24 + owner[2:].lower(),
            "0x" + "0" * 24 + operator[2:].lower(),
        ],
        "data": "0x" + format(1, "x").rjust(64, "0"),
    }


def test_set_approval_for_all_to_eoa_is_high():
    data = encode_call("setApprovalForAll(address,bool)", ["address", "bool"], [OPERATOR, True])
    client = FakeClient(
        rpc=tx(data=data),
        metadata={TOKEN: Response({"is_verified": True, "name": "NFT", "abi": SET_APPROVAL_ABI})},
        codes={OPERATOR: "0x"},
    )
    facts = source(client).fetch(TX, 1)
    assert facts.operator_approvals[0].operator == OPERATOR
    assert facts.operator_approvals[0].operator_is_contract is False

    report = analyze(facts)
    assert report.verdict.level == "high"
    finding = next(f for f in report.findings if f.rule_id == "operator-approval-eoa")
    assert finding.severity == "high"
    assert finding.evidence["operator"] == OPERATOR


def test_approval_for_all_log_to_market_contract_is_not_flagged():
    client = FakeClient(
        rpc={**tx(logs=[operator_log(SENDER, MARKET)]), "eth_call": allowance_hex()},
        metadata={TOKEN: Response({"is_verified": True, "name": "NFT"})},
        codes={MARKET: "0x6080"},
    )
    facts = source(client).fetch(TX, 1)
    assert facts.operator_approvals[0].source == "log"
    assert facts.operator_approvals[0].operator_is_contract is True
    assert all(finding.rule_id != "operator-approval-eoa" for finding in analyze(facts).findings)


def test_unlimited_permit_is_high_even_for_verified_token():
    data = encode_call(
        "permit(address,address,uint256,uint256,uint8,bytes32,bytes32)",
        ["address", "address", "uint256", "uint256", "uint8", "bytes32", "bytes32"],
        [SENDER, SPENDER, MAX_UINT, 0, 0, b"\x00" * 32, b"\x00" * 32],
    )
    client = FakeClient(
        rpc={**tx(data=data), "eth_call": allowance_hex()},
        metadata={TOKEN: Response({"is_verified": True, "name": "USDC", "abi": PERMIT_ABI})},
    )
    facts = source(client).fetch(TX, 1)
    assert facts.approvals[0].source == "permit"
    assert facts.approvals[0].amount == str(MAX_UINT)

    report = analyze(facts)
    assert report.verdict.level == "high"
    assert any(finding.rule_id == "unlimited-permit" for finding in report.findings)


def test_dai_permit_allowed_true_means_unlimited():
    data = encode_call(
        "permit(address,address,uint256,uint256,bool,uint8,bytes32,bytes32)",
        ["address", "address", "uint256", "uint256", "bool", "uint8", "bytes32", "bytes32"],
        [SENDER, SPENDER, 0, 0, True, 0, b"\x00" * 32, b"\x00" * 32],
    )
    client = FakeClient(
        rpc={**tx(data=data), "eth_call": allowance_hex()},
        metadata={TOKEN: Response({"is_verified": True, "name": "DAI", "abi": DAI_PERMIT_ABI})},
    )
    facts = source(client).fetch(TX, 1)
    assert facts.approvals[0].amount == str(MAX_UINT)


def test_finite_permit_is_not_flagged():
    data = encode_call(
        "permit(address,address,uint256,uint256,uint8,bytes32,bytes32)",
        ["address", "address", "uint256", "uint256", "uint8", "bytes32", "bytes32"],
        [SENDER, SPENDER, 100, 0, 0, b"\x00" * 32, b"\x00" * 32],
    )
    client = FakeClient(
        rpc={**tx(data=data), "eth_call": allowance_hex(100)},
        metadata={TOKEN: Response({"is_verified": True, "name": "USDC", "abi": PERMIT_ABI})},
    )
    facts = source(client).fetch(TX, 1)
    assert all(finding.rule_id != "unlimited-permit" for finding in analyze(facts).findings)


def test_builtin_decodes_permit2_approve():
    data = encode_call(
        "approve(address,address,uint160,uint48)",
        ["address", "address", "uint160", "uint48"],
        [TOKEN, SPENDER, 2**160 - 1, 0],
    )
    _selector, name, args = decode_input(data)
    assert name == "approve"
    assert args["token"] == TOKEN
    assert args["spender"] == SPENDER
    assert args["amount"] == str(2**160 - 1)
