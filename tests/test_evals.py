"""评测门禁:20 条用例,断言工具序列/参数/事实,不比对措辞。

用例见 `tests/evals/cases.jsonl`,执行与断言见 `tests/evals/harness.py`。
"""

import pytest
from evals.harness import check, load_cases, run_case

CASES = load_cases()


def test_eval_set_is_large_enough_and_ids_are_unique():
    ids = [case["id"] for case in CASES]
    assert len(ids) == len(set(ids)), "用例 id 不能重复"
    assert len(ids) >= 20, f"评测集至少 20 条,现在 {len(ids)} 条"


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_eval_case(case):
    trace = run_case(case)
    failures = check(case, trace)
    assert not failures, "\n".join(
        [
            *failures,
            f"轨迹:tools={trace.tools}",
            f"     args={trace.args}",
            f"     errors={trace.errors}",
            f"     final={trace.final[:500]}",
        ]
    )
