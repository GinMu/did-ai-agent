"""HTTP 契约:请求体与 SSE 事件。

事件只有四种,钱包只认这四种:
- text        流式/整段文本
- tool_request 需要钱包本机执行的工具(写操作会带 kind="confirm")
- error       失败(可展示给人)
- done        本轮结束
"""

from typing import Any, Literal

from pydantic import BaseModel, Field

from .risk.schema import UnsignedTx


class TxContext(BaseModel):
    """钱包随消息带上的交易上下文:已上链交易或待签交易,二选一。"""

    tx_hash: str | None = Field(default=None, max_length=200)
    unsigned_tx: UnsignedTx | None = None
    chain_id: int = Field(default=1, ge=1)
    origin: str | None = Field(default=None, max_length=2048)


class ChatRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=4000)
    context: TxContext | None = None


class ResumeRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    # tool_request 事件里带回来的请求 id:用于幂等回放,也用于拒绝"回错轮"的结果
    request_id: str | None = Field(default=None, max_length=200)
    approved: bool | None = None
    result: Any | None = None
    reason: str | None = None


class Event(BaseModel):
    type: Literal["text", "tool_request", "error", "done"]
    text: str | None = None
    tool: str | None = None
    kind: Literal["read", "confirm"] | None = None
    args: dict[str, Any] | None = None
    request_id: str | None = None
    # 本轮追踪 id(等于 turn_id):同一次对话的 chat / tool_request / resume 事件共用
    trace_id: str | None = None
    error: str | None = None
    # 机器可读的失败原因:rate_limited / policy / turn_failed / internal …
    error_code: str | None = None
