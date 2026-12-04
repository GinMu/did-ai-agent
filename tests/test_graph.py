import json

from langgraph.types import Command

from did_ai_agent.graph import build_graph, select_context
from did_ai_agent.planner import FakePlanner, Plan, Planner


def _first_turn(graph, session: str, message: str):
    cfg = {"configurable": {"thread_id": session}}
    body = {"session_id": session, "message": message, "turns": 0, "pending": None}
    return list(graph.stream(body, cfg, stream_mode="updates"))


def _resume(graph, session: str, decision):
    cfg = {"configurable": {"thread_id": session}}
    return list(graph.stream(Command(resume=decision), cfg, stream_mode="updates"))


def _interrupt_payload(chunks):
    for chunk in chunks:
        if "__interrupt__" in chunk:
            return chunk["__interrupt__"][0].value
    return None


def test_read_tool_round_trip_then_summarize():
    graph = build_graph(FakePlanner())
    payload = _interrupt_payload(_first_turn(graph, "g1", "看看我的凭证"))
    assert payload == {
        "tool": "list_credentials",
        "kind": "read",
        "args": {"limit": 20},
        # request_id 带轮次:同一会话不同轮的请求不会撞在一起
        "request_id": "g1:turn-0:0:list_credentials",
        "trace_id": "turn-0",
    }

    chunks = _resume(graph, "g1", {"result": [{"type": "A"}, {"type": "B"}]})
    text = [c["plan"]["final"] for c in chunks if "plan" in c and c["plan"].get("final")]
    assert text, chunks
    assert "2" in text[0]


def test_write_tool_is_marked_confirm():
    graph = build_graph(FakePlanner())
    payload = _interrupt_payload(_first_turn(graph, "g2", "帮我签一条登录消息"))
    assert payload["tool"] == "propose_sign_message"
    assert payload["kind"] == "confirm"


def test_unknown_capability_still_answers_without_tools():
    graph = build_graph(FakePlanner())
    chunks = _first_turn(graph, "g3", "你好")
    assert _interrupt_payload(chunks) is None
    assert any(c.get("plan", {}).get("final") for c in chunks)


def test_turn_cap_stops_the_loop():
    graph = build_graph(FakePlanner(), max_turns=0)
    chunks = _first_turn(graph, "g4", "看看我的凭证")
    assert _interrupt_payload(chunks) is None
    assert any("查得够多" in str(c) for c in chunks)


def test_interrupt_is_redacted():
    graph = build_graph(FakePlanner())
    payload = _interrupt_payload(_first_turn(graph, "g5", "看看我的凭证"))
    assert "privateKey" not in str(payload)


def test_knowledge_tool_runs_on_the_server_without_asking_the_wallet():
    """query_knowledge 是服务端本地工具:不产生 tool_request,也不等 resume。"""
    from did_ai_agent.metrics import Metrics

    metrics = Metrics()
    graph = build_graph(FakePlanner(), metrics=metrics)
    cfg = {"configurable": {"thread_id": "local-tool-1"}}
    body = {"session_id": "local-tool-1", "message": "介绍一下 did:swtc 方法", "turns": 0}
    events = list(graph.stream(body, cfg, stream_mode="updates"))
    # 一轮就把知识库检索跑完并给出回答:没有 __interrupt__
    assert not any("__interrupt__" in event for event in events), events
    state = graph.get_state(cfg).values
    assert state["history"][0]["tool"] == "query_knowledge"
    assert state["history"][0]["result"]["total"] >= 1
    # 模型侧只该看到正文:不要 id/来源/分数,避免回答里罗列"命中"
    assert "hits" not in state["history"][0]["result"]
    assert state["history"][0]["result"]["passages"]
    assert state.get("final")
    # 本地工具也要进指标,否则"工具耗时"只统计到钱包侧
    assert 'agent_tool_call_total{kind="read",tool="query_knowledge"} 1' in metrics.render()


class TimeoutPlanner(Planner):
    """模拟 provider 超时:错误要变成可读提示,而不是 500。"""

    def plan(self, message, history):
        raise TimeoutError("Request timed out")


def test_planner_timeout_becomes_a_readable_error():
    graph = build_graph(TimeoutPlanner())
    cfg = {"configurable": {"thread_id": "g9"}}
    chunks = list(
        graph.stream(
            {"session_id": "g9", "message": "你好", "turns": 0},
            cfg,
            stream_mode="updates",
        )
    )
    error = next((c["plan"]["error"] for c in chunks if c.get("plan", {}).get("error")), "")
    assert "超时" in error


class AlwaysTool(Planner):
    """一直要同一个工具:用来验证"本轮重复调用"的拦截。"""

    def plan(self, message, history):
        return Plan(tool="get_identity", args={}, tool_call_id="same")


def test_repeated_tool_call_is_blocked_and_reported():
    from did_ai_agent.metrics import Metrics

    metrics = Metrics()
    graph = build_graph(AlwaysTool(), max_turns=4, metrics=metrics)
    first = _first_turn(graph, "g6", "查身份")
    assert _interrupt_payload(first)["tool"] == "get_identity"

    # 钱包回来之后模型又要一次同样的调用:第二次不再挂起,而是把错误喂回模型
    second = _resume(graph, "g6", {"result": {"did": "did:swtc:abc"}})
    assert _interrupt_payload(second) is None, second

    state = graph.get_state({"configurable": {"thread_id": "g6"}}).values
    assert state["guard_hits"] >= 1
    guarded = [entry for entry in state["history"] if entry.get("guarded")]
    assert guarded and "重复调用" in guarded[0]["result"]["error"]
    assert 'agent_guard_hit_total{type="duplicate"}' in metrics.render()


def test_turn_budget_stops_a_run_that_takes_too_long():
    now = [0.0]
    graph = build_graph(FakePlanner(), turn_budget_seconds=10, clock=lambda: now[0])
    now[0] = 11.0  # 模拟"模型/钱包卡了 11 秒"
    cfg = {"configurable": {"thread_id": "g7"}}
    chunks = list(
        graph.stream(
            {"session_id": "g7", "message": "你好", "turns": 0, "started_at": 0.0},
            cfg,
            stream_mode="updates",
        )
    )
    error = next((c["plan"]["error"] for c in chunks if c.get("plan", {}).get("error")), "")
    assert "超过 10 秒" in error


def test_select_context_keeps_only_the_current_turn():
    history = [
        {"turn": "t1", "tool": "list_credentials", "args": {}, "result": {"a": "x" * 50}},
        {"turn": "t2", "tool": "list_credentials", "args": {}, "result": {"a": "y" * 50}},
    ]
    assert select_context(history, "t2", context_turns=0, max_chars=100_000) == [history[1]]
    assert select_context(history, "t2", context_turns=2, max_chars=100_000) == history


def test_select_context_drops_the_oldest_when_over_budget():
    history = [
        {"turn": "t1", "tool": "list_credentials", "args": {}, "result": {"a": "x" * 50}},
        {"turn": "t2", "tool": "list_credentials", "args": {}, "result": {"a": "y" * 50}},
    ]
    one_entry = len(json.dumps(history[0], ensure_ascii=False))
    # 预算只够放一条:先按轮保留两条,再按字符丢掉最旧的一条
    assert select_context(history, "t2", context_turns=2, max_chars=one_entry) == [history[1]]


def test_history_entries_carry_turn_and_timestamp():
    graph = build_graph(FakePlanner())
    cfg = {"configurable": {"thread_id": "g8"}}
    body = {
        "session_id": "g8",
        "message": "介绍一下 did:swtc 方法",
        "turns": 0,
        "turn_id": "turn-8",
    }
    list(graph.stream(body, cfg, stream_mode="updates"))
    entry = graph.get_state(cfg).values["history"][0]
    assert entry["turn"] == "turn-8"
    assert entry["at"].endswith("+00:00")


class TokenPlanner(Planner):
    """直接给最终回答,并带上 provider 报告的 token 用量。"""

    def plan(self, message, history):
        return Plan(text="好的", tokens_in=11, tokens_out=4)


def test_tokens_and_llm_latency_reach_metrics():
    from did_ai_agent.metrics import Metrics

    metrics = Metrics()
    graph = build_graph(TokenPlanner(), metrics=metrics)
    cfg = {"configurable": {"thread_id": "g10"}}
    list(
        graph.stream(
            {"session_id": "g10", "message": "你好", "turns": 0},
            cfg,
            stream_mode="updates",
        )
    )
    text = metrics.render()
    assert 'agent_tokens_total{direction="in"} 11' in text
    assert 'agent_tokens_total{direction="out"} 4' in text
    assert "agent_llm_latency_ms_count 1" in text
