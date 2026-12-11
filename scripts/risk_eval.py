"""跑风险规则评测集:python scripts/risk_eval.py [--cases tests/evals/risk_cases.jsonl]"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from did_ai_agent.risk import TxFacts, analyze
from did_ai_agent.risk.rules import RULES_VERSION

DEFAULT_CASES = Path(__file__).resolve().parent.parent / "tests" / "evals" / "risk_cases.jsonl"


def load_cases(path: Path) -> list[dict]:
    cases = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    return cases


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    failures = 0
    cases = load_cases(args.cases)
    for case in cases:
        report = analyze(TxFacts.model_validate(case["facts"]))
        expected = case["expect"]
        rules = sorted(finding.rule_id for finding in report.findings)
        missing = sorted(report.meta.missing)
        problems = []
        if report.verdict.level.value != expected["level"]:
            problems.append(f"level={report.verdict.level.value} want {expected['level']}")
        if rules != sorted(expected["rules"]):
            problems.append(f"rules={rules} want {sorted(expected['rules'])}")
        if missing != sorted(expected["missing"]):
            problems.append(f"missing={missing} want {sorted(expected['missing'])}")
        if problems:
            failures += 1
            print(f"FAIL {case['id']}: {'; '.join(problems)}")
        elif args.verbose:
            print(f"PASS {case['id']}: {report.verdict.level.value} {rules}")

    print(f"\n{len(cases) - failures}/{len(cases)} passed (rules {RULES_VERSION})")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
