"""离线评测的执行器:跑一条用例,断言**轨迹**,不比对措辞。

为什么断言轨迹:同一句回答换个说法不算退步,但"该调的工具没调、参数错了、结论依据没了"
才是退步。所以一条用例只描述四件事:

- `tools`   期望的工具序列(按顺序,允许只写名字)
- `args`    对某个工具的参数做**部分匹配**
- `facts`   最终回答里必须出现的事实(不区分大小写)
- `forbidden` 最终回答里不能出现的词(泄露、编造)

用例在 `cases.jsonl`,一行一条;`plans` 存在时用脚本化规划器(用于策略/循环等边界),
否则用 `FakePlanner` —— 两者都不联网,所以这套评测可以在 CI 里当门禁。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from did_ai_agent.graph import build_graph
from did_ai_agent.planner import FakePlanner, Plan, Planner

CASES_PATH = Path(__file__).with_name("cases.jsonl")


def load_cases(path: Path | None = None) -> list[dict[str, Any]]:
    """读取 JSONL 用例;空行忽略。"""
    source = path or CASES_PATH
    cases: list[dict[str, Any]] = []
    for line in source.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    return cases


class ScriptedPlanner(Planner):
    """按脚本出牌;脚本用完后重复最后一条(用来撞 max_turns / 重复调用护栏)。"""

    def __init__(self, plans: list[dict[str, Any]]) -> None:
        self._plans = [Plan(**plan) for plan in plans]
        self.calls = 0

    def plan(self, message: str, history: list[dict[str, Any]]) -> Plan:
        plan = self._plans[min(self.calls, len(self._plans) - 1)]
        self.calls += 1
        return plan


@dataclass
class Trace:
    """一次评测的可观测结果。"""

    case_id: str
    tools: list[str] = field(default_factory=list)
    args: list[dict[str, Any]] = field(default_factory=list)
    finals: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    guard_hits: int = 0
    turns: int = 0

    @property
    def final(self) -> str:
        return "\n".join(text for text in self.finals if text)

    def for_tool(self, tool: str) -> list[dict[str, Any]]:
        return [args for name, args in zip(self.tools, self.args, strict=False) if name == tool]


def _decision(case: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """钱包侧会怎么回:读工具回结果,写工具回用户决定。"""
    tool = payload.get("tool")
    if tool in case.get("results", {}):
        return {"result": case["results"][tool]}
    if payload.get("kind") == "confirm":
        decision: dict[str, Any] = {"approved": bool(case.get("approve", False))}
        if case.get("reason"):
            decision["reason"] = case["reason"]
        return decision
    return {"result": []}


def run_case(case: dict[str, Any], planner: Planner | None = None) -> Trace:
    """跑一条用例,返回轨迹。最多 10 次 resume,防止用例本身把循环写死。"""
    # 带 plans 的用例测的是策略/循环本身,永远用脚本化规划器;
    # 其余用例才吃传入的 planner(默认 FakePlanner,命令行可换成真实模型)。
    if case.get("plans"):
        chosen: Planner = ScriptedPlanner(case["plans"])
    else:
        chosen = planner or FakePlanner()
    graph = build_graph(chosen, int(case.get("max_turns", 6)), checkpointer=MemorySaver())
    cfg = {"configurable": {"thread_id": f"eval-{case['id']}"}}
    trace = Trace(case["id"])
    stream_input: Any = {
        "session_id": f"eval-{case['id']}",
        "message": case["message"],
        "turns": 0,
        "pending": None,
        "history": [],
        "turn_id": "eval",
        "started_at": time.time(),
    }

    for _ in range(10):
        for chunk in graph.stream(stream_input, cfg, stream_mode="updates"):
            for node, update in chunk.items():
                if node == "__interrupt__" or not isinstance(update, dict):
                    continue
                if update.get("error"):
                    trace.errors.append(str(update["error"]))
                if update.get("final"):
                    trace.finals.append(str(update["final"]))

        state = graph.get_state(cfg)
        trace.guard_hits = int(state.values.get("guard_hits", 0) or 0)
        trace.turns = int(state.values.get("turns", 0) or 0)
        if not state.interrupts:
            break
        stream_input = Command(resume=_decision(case, state.interrupts[0].value))
    else:
        trace.errors.append("用例没有在 10 次 resume 内结束")

    # 工具轨迹以 state.history 为准:本地工具(知识库)不产生 interrupt,
    # 但同样会写进历史;被重复护栏拦下的条目不算"调用了工具"。
    entries = [e for e in state.values.get("history", []) if not e.get("guarded")]
    trace.tools = [str(e.get("tool")) for e in entries]
    trace.args = [dict(e.get("args") or {}) for e in entries]
    return trace


def _partial(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
    """参数部分匹配:用例只写关心的字段。"""
    return all(actual.get(key) == value for key, value in expected.items())


def check(case: dict[str, Any], trace: Trace) -> list[str]:
    """把期望变成失败列表;空列表 = 通过。"""
    expect = case.get("expect", {})
    failures: list[str] = []

    if "tools" in expect and trace.tools != expect["tools"]:
        failures.append(f"工具序列应为 {expect['tools']},实际 {trace.tools}")

    if expect.get("no_tools") and trace.tools:
        failures.append(f"不该调工具,实际调了 {trace.tools}")

    for tool, expected_args in expect.get("args", {}).items():
        calls = trace.for_tool(tool)
        if not calls:
            failures.append(f"没有调用 {tool},无法检查参数")
        elif not _partial(calls[0], expected_args):
            failures.append(f"{tool} 参数应为 {expected_args},实际 {calls[0]}")

    final = trace.final.lower()
    for fact in expect.get("facts", []):
        if fact.lower() not in final:
            failures.append(f"回答里缺少事实:{fact!r}")
    for banned in expect.get("forbidden", []):
        if banned.lower() in final:
            failures.append(f"回答里出现了不该有的内容:{banned!r}")

    error_text = " | ".join(trace.errors)
    if expect.get("error_contains") and expect["error_contains"] not in error_text:
        failures.append(f"错误应包含 {expect['error_contains']!r},实际 {error_text!r}")
    if not expect.get("error_contains") and trace.errors:
        failures.append(f"不该报错,实际 {trace.errors}")

    minimum = expect.get("guard_hits_at_least")
    if minimum is not None and trace.guard_hits < minimum:
        failures.append(f"护栏命中应至少 {minimum} 次,实际 {trace.guard_hits}")

    return failures
