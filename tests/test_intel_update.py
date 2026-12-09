"""增量同步:条件请求(ETag)、行级 diff、坏响应处理。"""

from pathlib import Path

import pytest

from did_ai_agent.intel.store import IntelStore
from did_ai_agent.intel.update import (
    CHAINALYSIS_SANCTIONS,
    ETH_LABELS_ACCOUNTS,
    OFAC_SANCTIONS,
    SCAMSNIFFER_ADDRESSES,
    SCAMSNIFFER_DOMAINS,
    SourceSpec,
    UpdateError,
    parse_chainalysis_index,
    parse_domains,
    parse_flags,
    parse_labels,
    parse_ofac_flags,
    update_all,
    update_source,
)

A = "0x" + "11" * 20
B = "0x" + "22" * 20
C = "0x" + "33" * 20


class Response:
    def __init__(self, status=200, payload=None, etag=None, json_error=False, text=""):
        self.status_code = status
        self._payload = payload
        self.headers = {"etag": etag} if etag else {}
        self._json_error = json_error
        self.text = text

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


class FakeClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def get(self, url, headers=None, follow_redirects=True):
        self.calls.append({"url": url, "headers": headers or {}})
        return self._responses.pop(0)


def store(tmp_path: Path) -> IntelStore:
    return IntelStore.open(tmp_path / "intel.sqlite", create=True)


def test_parse_flags_skips_invalid_entries():
    flags = parse_flags(SCAMSNIFFER_ADDRESSES, [A, "not-an-address", 123, A.upper()])
    assert [flag.address for flag in flags] == [A, A]  # 统一小写
    assert all(flag.chain_id == 0 for flag in flags)


def test_parse_labels_uses_nametag_then_label():
    labels = parse_labels(
        ETH_LABELS_ACCOUNTS,
        [
            {"address": A, "chainId": 1, "nameTag": "Binance 14", "label": "cex"},
            {"address": B, "chainId": 1, "label": "dex"},
            {"address": "bad", "chainId": 1, "nameTag": "x"},
        ],
    )
    assert labels[0].name == "Binance 14"
    assert labels[1].name == "dex"
    assert len(labels) == 2


def test_parse_labels_skips_placeholder_names():
    labels = parse_labels(
        ETH_LABELS_ACCOUNTS,
        [
            {"address": A, "chainId": 1, "nameTag": "Null: 0x444...444"},
            {"address": B, "chainId": 1, "nameTag": "Unknown contract"},
        ],
    )
    assert labels == []


def test_first_sync_writes_rows_and_etag(tmp_path):
    db = store(tmp_path)
    client = FakeClient([Response(payload=[A, B], etag="v1")])
    result = update_source(db, SCAMSNIFFER_ADDRESSES, client)

    assert result.status == "updated"
    assert result.added == 2
    assert db.flag(A, 1) is not None
    assert db.meta(SCAMSNIFFER_ADDRESSES.name)["etag"] == "v1"
    db.close()


def test_second_sync_uses_conditional_request(tmp_path):
    db = store(tmp_path)
    update_source(db, SCAMSNIFFER_ADDRESSES, FakeClient([Response(payload=[A], etag="v1")]))
    client = FakeClient([Response(status=304)])
    result = update_source(db, SCAMSNIFFER_ADDRESSES, client)

    assert result.status == "not_modified"
    assert client.calls[0]["headers"]["If-None-Match"] == "v1"
    db.close()


def test_sync_only_writes_the_delta(tmp_path):
    db = store(tmp_path)
    update_source(db, SCAMSNIFFER_ADDRESSES, FakeClient([Response(payload=[A, B], etag="v1")]))

    client = FakeClient([Response(payload=[B, C], etag="v2")])
    result = update_source(db, SCAMSNIFFER_ADDRESSES, client)

    assert (result.added, result.removed, result.changed) == (1, 1, 0)
    assert db.flag(A, 1) is None
    assert db.flag(C, 1) is not None
    db.close()


def test_force_ignores_etag(tmp_path):
    db = store(tmp_path)
    update_source(db, SCAMSNIFFER_ADDRESSES, FakeClient([Response(payload=[A], etag="v1")]))
    client = FakeClient([Response(payload=[A], etag="v1")])
    update_source(db, SCAMSNIFFER_ADDRESSES, client, force=True)
    assert "If-None-Match" not in client.calls[0]["headers"]
    db.close()


def test_http_error_raises(tmp_path):
    db = store(tmp_path)
    with pytest.raises(UpdateError, match="HTTP 500"):
        update_source(db, SCAMSNIFFER_ADDRESSES, FakeClient([Response(status=500)]))
    db.close()


def test_non_json_raises(tmp_path):
    db = store(tmp_path)
    with pytest.raises(UpdateError, match="不是 JSON"):
        update_source(db, SCAMSNIFFER_ADDRESSES, FakeClient([Response(json_error=True)]))
    db.close()


def _ofac_id(address: str, kind: str = "ETH") -> str:
    return (
        f"<id><idType>Digital Currency Address - {kind}</idType><idNumber>{address}</idNumber></id>"
    )


def test_parse_ofac_flags_keeps_only_evm_addresses():
    xml = (
        '<sdnList xmlns="https://sanctionslistservice.ofac.treas.gov/api/'
        'PublicationPreview/exports/XML"><sdnEntry><idList>'
        + _ofac_id(A)
        + _ofac_id(B)
        + _ofac_id("TXYZ123", "TRX")
        + _ofac_id(A)
        + "</idList></sdnEntry></sdnList>"
    )
    flags = parse_ofac_flags(OFAC_SANCTIONS, xml)
    assert [flag.address for flag in flags] == [A, B]
    assert flags[0].source == "ofac-sanctions"


def test_parse_chainalysis_index_flattens_blocks():
    flags = parse_chainalysis_index(
        CHAINALYSIS_SANCTIONS,
        [
            {"blockNum": 1, "addrs": [A, B]},
            {"blockNum": 2, "addrs": [B, "not-an-address"]},
        ],
    )
    assert [flag.address for flag in flags] == [A, B]


def test_ofac_source_reads_xml_text(tmp_path):
    db = store(tmp_path)
    xml = "<sdnList><sdnEntry><idList>" + _ofac_id(A) + "</idList></sdnEntry></sdnList>"
    result = update_source(db, OFAC_SANCTIONS, FakeClient([Response(text=xml, etag="o1")]))
    assert result.added == 1
    hit = db.flag(A, 56)
    assert hit.source == "ofac-sanctions"
    assert "OFAC" in hit.reason
    db.close()


def test_update_all_covers_every_source(tmp_path):
    db = store(tmp_path)
    client = FakeClient(
        [
            Response(payload=[A], etag="s1"),
            Response(payload=[{"address": B, "chainId": 1, "nameTag": "Binance"}], etag="l1"),
        ]
    )
    results = update_all(db, client, sources=(SCAMSNIFFER_ADDRESSES, ETH_LABELS_ACCOUNTS))
    assert [result.source for result in results] == [
        SCAMSNIFFER_ADDRESSES.name,
        ETH_LABELS_ACCOUNTS.name,
    ]
    assert db.label(B, 1).name == "Binance"
    db.close()


def test_unknown_kind_is_not_silently_ignored(tmp_path):
    db = store(tmp_path)
    spec = SourceSpec(name="weird", url="https://example", kind="labels")
    with pytest.raises(UpdateError):
        update_source(db, spec, FakeClient([Response(payload={"not": "list"})]))
    db.close()


def test_parse_domains_filters_invalid():
    domains = parse_domains(
        SCAMSNIFFER_DOMAINS,
        ["Phish.Example", "bad domain", "http://x.com", 123, "a.b.example.com."],
    )
    assert [item.domain for item in domains] == ["a.b.example.com", "phish.example"]


def test_domain_source_is_incremental(tmp_path):
    db = store(tmp_path)
    client = FakeClient([Response(payload=["a.com", "b.com"], etag="d1")])
    first = update_source(db, SCAMSNIFFER_DOMAINS, client)
    assert first.added == 2
    assert db.domain_flag("sub.a.com") is not None

    second = update_source(db, SCAMSNIFFER_DOMAINS, FakeClient([Response(status=304)]))
    assert second.status == "not_modified"

    third = update_source(
        db, SCAMSNIFFER_DOMAINS, FakeClient([Response(payload=["b.com", "c.com"], etag="d2")])
    )
    assert (third.added, third.removed, third.changed) == (1, 1, 0)
    assert db.domain_flag("a.com") is None
    db.close()
