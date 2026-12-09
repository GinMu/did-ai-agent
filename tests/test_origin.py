"""origin 解析与钓鱼域名库。"""

import pytest

from did_ai_agent.intel import IntelStore
from did_ai_agent.intel.store import DomainFlag
from did_ai_agent.risk.facts import TxFacts
from did_ai_agent.risk.origin import domain_candidates, parse_origin


def test_parse_full_url():
    origin = parse_origin("https://Claim-Paws.Community/claim?id=1")
    assert origin.domain == "claim-paws.community"
    assert origin.url.startswith("https://")


def test_parse_bare_domain_and_port():
    assert parse_origin("example.com:8080").domain == "example.com"


def test_parse_rejects_empty_or_hostless():
    with pytest.raises(ValueError):
        parse_origin("")
    with pytest.raises(ValueError):
        parse_origin("http://localhost")


def test_domain_candidates_match_parents():
    assert domain_candidates("a.b.example.com") == [
        "a.b.example.com",
        "b.example.com",
        "example.com",
    ]
    assert domain_candidates("example.com") == ["example.com"]


def test_domain_lookup_matches_parent_and_subdomain(tmp_path):
    db = IntelStore.open(tmp_path / "intel.sqlite", create=True)
    db.sync_domains("test", [DomainFlag("example.com", "钓鱼域名", "test")])
    assert db.domain_flag("a.b.example.com").reason == "钓鱼域名"
    assert db.domain_flag("example.com").reason == "钓鱼域名"
    assert db.domain_flag("example.org") is None
    db.close()


def test_domain_sync_is_incremental(tmp_path):
    db = IntelStore.open(tmp_path / "intel.sqlite", create=True)
    assert db.sync_domains("test", [DomainFlag("a.com", "x", "test")]).added == 1
    assert db.sync_domains("test", [DomainFlag("a.com", "x", "test")]).changed == 0
    assert db.sync_domains("test", [DomainFlag("a.com", "y", "test")]).changed == 1
    assert db.sync_domains("test", []).removed == 1
    assert db.has_domains() is False
    db.close()


def test_enrich_flags_origin(tmp_path):
    db = IntelStore.open(tmp_path / "intel.sqlite", create=True)
    db.sync_domains("test", [DomainFlag("phish.example", "钓鱼站", "test")])
    facts = TxFacts(
        chain_id=1,
        sender="0x" + "11" * 20,
        origin="https://phish.example/claim",
        origin_domain="phish.example",
    )
    enriched = db.enrich(facts)
    assert enriched.origin_flagged is True
    assert enriched.origin_intel_loaded is True
    assert enriched.origin_reason == "钓鱼站"
    db.close()


def test_enrich_marks_missing_domain_intel(tmp_path):
    db = IntelStore.open(tmp_path / "intel.sqlite", create=True)
    facts = TxFacts(
        chain_id=56,
        sender="0x" + "11" * 20,
        origin="https://phish.example/claim",
        origin_domain="phish.example",
    )
    enriched = db.enrich(facts)
    assert enriched.origin_flagged is False
    assert enriched.origin_intel_loaded is False
    db.close()
