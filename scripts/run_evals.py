"""跑评测集,打印每条用例的轨迹与失败原因。

    uv run python scripts/run_evals.py                 # 离线(假模型),与 CI 门禁一致
    uv run python scripts/run_evals.py --planner model # 真实模型(需要 key,不进门禁)

带 `plans` 的用例始终用脚本化规划器 —— 它们验证的是策略与循环,不是模型的临场发挥。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from evals.harness import check, load_cases, run_case  # noqa: E402

from did_ai_agent.config import get_settings, resolve_api_key  # noqa: E402
from did_ai_agent.planner import LangChainPlanner, Planner  # noqa: E402


def _model_planner() -> Planner:
    settings = get_settings()
    api_key = resolve_api_key(settings)
    if not api_key:
        raise SystemExit("缺少 API key:设置 DEEPSEEK_API_KEY 或 DID_AI_API_KEY")
    return LangChainPlanner.from_config(
        settings.model,
        temperature=settings.temperature,
        api_key=api_key,
        base_url=settings.base_url or None,
        timeout=settings.model_timeout_seconds or None,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="跑 did-ai-agent 的离线评测集")
    parser.add_argument("--planner", choices=["fake", "model"], default="fake")
    parser.add_argument("--only", default="", help="只跑 id 含该子串的用例")
    args = parser.parse_args(argv)

    cases = [case for case in load_cases() if args.only in case["id"]]
    if not cases:
        print("没有匹配的用例")
        return 2
    planner = _model_planner() if args.planner == "model" else None

    failed = 0
    for case in cases:
        trace = run_case(case, planner)
        problems = check(case, trace)
        failed += bool(problems)
        print(f"{'PASS' if not problems else 'FAIL'} {case['id']:<28} tools={trace.tools}")
        for problem in problems:
            print(f"     - {problem}")
        if problems:
            print(f"     final={trace.final[:300]}")

    print(f"\n{len(cases) - failed}/{len(cases)} passed ({args.planner})")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
