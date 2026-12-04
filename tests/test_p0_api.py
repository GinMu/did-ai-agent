"""P0 契约:会话生命周期、409/410/429、resume 幂等、跨轮上下文边界。

这些用例直接打 HTTP,用独立的 Runtime(内存 checkpointer + 假时钟),
所以不会和别的用例共享会话。
"""

import json

import pytest
from fastapi.testclient import TestClient

from did_ai_agent.app import app, build_runtime
from did_ai_agent.config import Settings
from did_ai_agent.policy import RateLimiter
from did_ai_agent.sessions import SessionStore

client = TestClient(app)


@pytest.fixture
def rt():
    """每个用例一份干净的运行时(独立 checkpointer / 限流 / 会话表)。

    手动存取 `app.state.runtime`:Starlette 的 State 把属性放在 `_state` 里,
    而 pytest 的 monkeypatch 只认 `__dict__`,会在 teardown 时把属性删掉。
    """
    previous = app.state.runtime
    runtime = build_runtime(
        Settings(
            planner="fake",
            model="",
            checkpoint_backend="memory",
            session_ttl_seconds=600,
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


def _tool_request(resp) -> dict:
    return next(event for event in _events(resp) if event["type"] == "tool_request")


def _chat(session: str, message: str = "看看我的凭证"):
    return client.post("/chat", json={"session_id": session, "message": message})


def _resume(session: str, *, request_id: str | None = None, result=None):
    payload = {"session_id": session, "result": result if result is not None else [{"type": "A"}]}
    if request_id is not None:
        payload["request_id"] = request_id
    return client.post("/resume", json=payload)


def test_resume_without_pending_returns_409(rt):
    resp = _resume("p0-none")
    assert resp.status_code == 409
    assert resp.json()["error_code"] == "no_pending"


def test_resume_after_finished_turn_returns_409(rt):
    first = _chat("p0-done")
    request_id = _tool_request(first)["request_id"]
    assert _resume("p0-done", request_id=request_id).status_code == 200

    # 不带 request_id:没有挂起,绝不能"重新开一轮"
    again = _resume("p0-done")
    assert again.status_code == 409
    assert again.json()["error_code"] == "no_pending"


def test_stale_request_id_is_rejected(rt):
    request_id = _tool_request(_chat("p0-stale"))["request_id"]
    resp = _resume("p0-stale", request_id="someone-elses-request")
    assert resp.status_code == 409
    assert resp.json()["error_code"] == "stale_request"
    assert request_id  # 真实的挂起还在,没被这次错误请求消耗掉


def test_resume_is_idempotent_for_the_same_request_id(rt):
    request_id = _tool_request(_chat("p0-idem"))["request_id"]
    first = _resume("p0-idem", request_id=request_id)
    second = _resume("p0-idem", request_id=request_id)

    assert first.status_code == second.status_code == 200
    assert first.text == second.text  # 同样的 SSE,不是重新跑一遍模型
    resumes = [entry for entry in rt.audit.entries() if entry.event == "resume"]
    assert len(resumes) == 1


def test_second_question_does_not_reuse_the_last_turn_history(rt):
    session = "p0-fresh"
    first = _tool_request(_chat(session))
    assert _resume(session, request_id=first["request_id"]).status_code == 200

    second = _chat(session)
    again = _tool_request(second)  # 关键:仍然重新取数,而不是拿上一轮结果直接回答
    assert again["tool"] == "list_credentials"
    assert again["request_id"] != first["request_id"]


def test_new_chat_discards_an_unfinished_tool_request(rt):
    first = _tool_request(_chat("p0-abandon"))
    second = _tool_request(_chat("p0-abandon"))
    assert second["request_id"] != first["request_id"]
    # 旧的那次 resume 现在应该没有挂起可接
    assert _resume("p0-abandon", request_id=first["request_id"]).status_code == 409


def test_expired_session_returns_410(rt):
    now = [0.0]
    rt.sessions = SessionStore(ttl_seconds=10, max_count=100, clock=lambda: now[0])

    request_id = _tool_request(_chat("p0-ttl"))["request_id"]
    now[0] = 100.0
    resp = _resume("p0-ttl", request_id=request_id)
    assert resp.status_code == 410
    assert resp.json()["error_code"] == "session_expired"


def test_busy_session_is_rejected(rt):
    assert rt.inflight.enter("p0-busy")
    try:
        resp = _chat("p0-busy")
    finally:
        rt.inflight.leave("p0-busy")
    assert resp.status_code == 409
    assert resp.json()["error_code"] == "busy"


def test_rate_limit_also_covers_resume(rt):
    rt.limiter = RateLimiter(per_minute=1)
    request_id = _tool_request(_chat("p0-rate"))["request_id"]
    resp = _resume("p0-rate", request_id=request_id)
    assert resp.status_code == 429
    assert resp.json()["error_code"] == "rate_limited"
