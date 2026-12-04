"""持久化:进程重启后,未完成的会话仍能 /resume 续跑。

用真的 SQLite 文件,不走内存 checkpointer —— 这才是"重启不丢"的证明。
"""

import json
import time

from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from did_ai_agent import app as app_module
from did_ai_agent.app import build_checkpointer, build_runtime
from did_ai_agent.config import Settings


def _settings(tmp_path) -> Settings:
    return Settings(
        planner="fake",
        model="",
        checkpoint_backend="sqlite",
        checkpoint_path=str(tmp_path / "checkpoints.sqlite"),
    )


def _body(session: str) -> dict:
    return {
        "session_id": session,
        "message": "看看我的凭证",
        "turns": 0,
        "pending": None,
        "history": [],
        "turn_id": "t1",
        "started_at": time.time(),
    }


def test_sqlite_checkpointer_is_what_the_runtime_uses(tmp_path):
    assert isinstance(build_checkpointer(_settings(tmp_path)), SqliteSaver)


def test_unfinished_session_survives_a_runtime_rebuild(tmp_path):
    settings = _settings(tmp_path)
    cfg = {"configurable": {"thread_id": "persist-1"}}

    first = build_runtime(settings)
    chunks = list(first.graph.stream(_body("persist-1"), cfg, stream_mode="updates"))
    assert any("__interrupt__" in chunk for chunk in chunks)
    assert first.graph.get_state(cfg).next  # 写着待执行的节点

    # 模拟进程重启:换一份运行时,连内存里的会话表都没有了
    second = build_runtime(settings)
    out = list(
        second.graph.stream(Command(resume={"result": [{"type": "A"}]}), cfg, stream_mode="updates")
    )
    finals = [
        chunk["plan"]["final"] for chunk in out if "plan" in chunk and chunk["plan"].get("final")
    ]
    assert finals
    assert "1" in finals[0]
    assert not second.graph.get_state(cfg).next


def test_http_resume_survives_a_restart(tmp_path):
    """HTTP 层也要证明:重启后客户端手上的 request_id 仍然能交回结果。"""
    settings = _settings(tmp_path)
    client = TestClient(app_module.app)
    previous = app_module.app.state.runtime
    try:
        app_module.app.state.runtime = build_runtime(settings)
        first = client.post("/chat", json={"session_id": "persist-http", "message": "看看我的凭证"})
        request_id = next(
            json.loads(line[len("data: ") :])["request_id"]
            for line in first.text.splitlines()
            if line.startswith("data: ") and "tool_request" in line
        )

        # 模拟重启:会话表、幂等台账、checkpointer 对象全部换新,只有 SQLite 文件还在
        app_module.app.state.runtime = build_runtime(settings)
        resumed = client.post(
            "/resume",
            json={
                "session_id": "persist-http",
                "request_id": request_id,
                "result": [{"type": "A"}],
            },
        )
        assert resumed.status_code == 200
        assert '"done"' in resumed.text
        assert "凭证" in resumed.text
    finally:
        app_module.app.state.runtime = previous
