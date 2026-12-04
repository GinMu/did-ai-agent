"""W6:SSE 事件带 trace_id,`/metrics` 能看到每轮请求、工具耗时与错误分类。"""

import json

import pytest
from fastapi.testclient import TestClient

from did_ai_agent.app import app, build_runtime
from did_ai_agent.config import Settings
from did_ai_agent.planner import Plan, Planner

client = TestClient(app)


@pytest.fixture
def rt():
    previous = app.state.runtime
    runtime = build_runtime(
        Settings(
            planner="fake",
            model="",
            checkpoint_backend="memory",
            rate_limit_per_min=100,
        )
    )
    app.state.runtime = runtime
    try:
        yield runtime
    finally:
        app.state.runtime = previous


def _events(resp) -> list[dict]:
    return [
        json.loads(line[len("data: ") :])
        for line in resp.text.splitlines()
        if line.startswith("data: ")
    ]


def _chat(session: str, message: str = "看看我的凭证"):
    return client.post("/chat", json={"session_id": session, "message": message})


def test_chat_and_resume_share_one_trace_id(rt):
    chat_events = _events(_chat("obs-trace"))
    tool_request = next(event for event in chat_events if event["type"] == "tool_request")
    trace_id = tool_request["trace_id"]
    assert trace_id

    resumed = client.post(
        "/resume",
        json={
            "session_id": "obs-trace",
            "request_id": tool_request["request_id"],
            "result": [{"type": "A"}],
        },
    )
    resume_events = _events(resumed)
    assert {event["trace_id"] for event in resume_events} == {trace_id}


def test_metrics_endpoint_covers_turn_tool_and_errors(rt):
    tool_request = next(
        event for event in _events(_chat("obs-metrics")) if event["type"] == "tool_request"
    )
    client.post(
        "/resume",
        json={
            "session_id": "obs-metrics",
            "request_id": tool_request["request_id"],
            "result": [{"type": "A"}],
        },
    )

    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    text = resp.text
    assert 'agent_chat_total{status="ok"} 1' in text
    assert 'agent_tool_call_total{kind="read",tool="list_credentials"} 1' in text
    assert 'agent_tool_latency_ms_count{kind="read",tool="list_credentials"} 1' in text
    assert 'agent_turn_latency_ms_count{phase="chat"} 1' in text
    assert 'agent_turn_latency_ms_count{phase="resume"} 1' in text


class BadToolPlanner(Planner):
    """永远请求一个白名单外的工具:让策略层报错。"""

    def plan(self, message, history):
        return Plan(tool="rm_rf", args={})


def test_failed_turn_is_counted_by_error_code():
    previous = app.state.runtime
    runtime = build_runtime(
        Settings(planner="fake", model="", checkpoint_backend="memory"),
        planner=BadToolPlanner(),
    )
    app.state.runtime = runtime
    try:
        events = _events(_chat("obs-error"))
        error = next(event for event in events if event["type"] == "error")
        assert error["error_code"] == "turn_failed"

        text = client.get("/metrics").text
        assert 'agent_chat_total{status="error"} 1' in text
        assert 'agent_errors_total{code="turn_failed"} 1' in text
    finally:
        app.state.runtime = previous
