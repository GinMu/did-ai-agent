"""风险规则评测集:固定 facts → 期望等级/规则/缺失项,防止规则漂移。"""

import json
from pathlib import Path

import pytest

from did_ai_agent.risk import TxFacts, analyze
from did_ai_agent.risk.rules import RULES_VERSION
from did_ai_agent.risk.schema import Severity

CASES = [
    json.loads(line)
    for line in (Path(__file__).parent / "evals" / "risk_cases.jsonl")
    .read_text(encoding="utf-8")
    .splitlines()
    if line.strip()
]


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_risk_case(case):
    facts = TxFacts.model_validate(case["facts"])
    report = analyze(facts)
    expected = case["expect"]

    assert report.meta.rules_version == RULES_VERSION
    assert report.verdict.level.value == expected["level"]
    assert sorted(finding.rule_id for finding in report.findings) == sorted(expected["rules"])
    assert sorted(report.meta.missing) == sorted(expected["missing"])
    for finding in report.findings:
        assert finding.severity in Severity
        assert finding.evidence
        assert finding.remediation

    again = analyze(facts)
    assert again.verdict == report.verdict
    assert again.findings == report.findings
    assert again.meta.missing == report.meta.missing
