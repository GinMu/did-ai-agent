"""FastAPI 外壳:/healthz、/chat(SSE)、/resume(SSE)、/audit。

钱包只需要认 SSE 里四种事件:

    text          文本片段(流式时会有很多条)
    tool_request  需要钱包**本机**执行的工具;写操作 kind="confirm"
    error         失败(可直接展示给人),带 error_code
    done          本轮结束

HTTP 状态码则是给"客户端逻辑"看的:

    409 busy / pending_exists / no_pending / stale_request   状态不对,不要重试同一条
    410 session_expired                                      会话过期,换新的 session_id
    429 rate_limited                                         太快了,退避后再来

为什么用 SSE 而不是 WebSocket:单向流、走普通 HTTP、断线重连简单,钱包两端都容易实现。

这个文件还负责三件"服务级"的事,细节见 `sessions.py`:
- 会话 TTL / LRU 淘汰,淘汰时同步删 checkpoint;
- 同一会话在途互斥(409 busy);
- `/resume` 幂等:同一个 request_id 重试时直接回放上次的事件,不再进图。
"""

from __future__ import annotations

import secrets
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from . import __version__
from .audit import AuditLog
from .config import Settings, get_settings
from .graph import build_graph
from .intel import GoPlusClient, GoPlusIntel, IntelStore
from .logging_setup import configure as configure_logging
from .logging_setup import log_chat, log_error, log_resume, log_tool_request
from .metrics import Metrics
from .planner import Planner, build_planner
from .policy import PolicyError, RateLimiter
from .protocol import ChatRequest, Event, ResumeRequest
from .risk import (
    AnalyzeRequest,
    FactSource,
    FactSourceError,
    SourceUnavailable,
    TxNotFound,
    UnsignedRequiresRpc,
    UnsignedTx,
    UnsupportedChain,
    build_fact_source,
)
from .risk.cache import ReportCache
from .risk.chains import ChainConfig, build_chains
from .risk.chains import describe as describe_chains
from .risk.origin import InvalidOrigin
from .risk.service import RiskService
from .risk.tool_view import report_for_model
from .sessions import InFlight, ResumeLedger, SessionStatus, SessionStore
from .tools.registry import TOOLS


@dataclass
class Runtime:
    """一个进程里所有有状态的东西。

    做成一个对象而不是模块级全局,是为了让测试能整体换掉一份(独立的
    checkpointer、独立的 TTL、独立的假时钟),而不用重新 import 模块。
    """

    settings: Settings
    planner: Planner
    graph: Any
    audit: AuditLog
    limiter: RateLimiter
    sessions: SessionStore
    ledger: ResumeLedger
    inflight: InFlight
    fact_source: FactSource
    risk: RiskService
    risk_cache: ReportCache
    risk_limiter: RateLimiter
    chains: dict[int, ChainConfig]
    intel: IntelStore
    goplus: GoPlusIntel | None
    metrics: Metrics
    # request_id → 钱包开始处理的时间,用于工具侧耗时(monotonic 秒)
    pending_since: dict[str, float]


def build_checkpointer(settings: Settings) -> Any:
    """按配置选 checkpointer:sqlite(默认,重启不丢)或 memory(测试用)。"""
    if settings.checkpoint_backend != "sqlite":
        return MemorySaver()
    from langgraph.checkpoint.sqlite import SqliteSaver

    path = Path(settings.checkpoint_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # FastAPI 的同步端点跑在线程池里,所以连接要允许跨线程;SqliteSaver 自己带锁。
    connection = sqlite3.connect(path, check_same_thread=False)
    return SqliteSaver(connection)


def build_runtime(settings: Settings | None = None, planner: Planner | None = None) -> Runtime:
    """按配置装配一份运行时(测试会用它造隔离的实例)。"""
    resolved = settings or get_settings()
    chosen = planner or build_planner(resolved)
    chains = build_chains(resolved)
    metrics = Metrics()
    intel = IntelStore.open(resolved.intel_db) if resolved.intel_enabled else IntelStore.empty()
    goplus = None
    if resolved.goplus_enabled:
        goplus = GoPlusIntel(
            intel,
            GoPlusClient(resolved.goplus_app_key, resolved.goplus_app_secret),
            ttl_seconds=resolved.goplus_ttl_seconds,
            max_checks=resolved.goplus_max_checks,
            max_token_checks=resolved.goplus_max_token_checks,
            metrics=metrics,
        )
    fact_source = build_fact_source(resolved, chains)
    holder: dict[str, Runtime] = {}

    def analyze_transaction_tool(args: dict[str, Any], state: Any) -> dict[str, Any]:
        runtime = holder["runtime"]
        # 模型可以只调用工具不带参数:这时用钱包随 /chat 带来的上下文
        merged = {**(state.get("context") or {}), **{k: v for k, v in args.items() if v}}
        unsigned = merged.get("unsigned_tx")
        try:
            report = runtime.risk.analyze(
                tx_hash=merged.get("tx_hash"),
                unsigned_tx=(
                    UnsignedTx.model_validate(unsigned) if isinstance(unsigned, dict) else None
                ),
                chain_id=int(merged.get("chain_id") or 1),
                origin=merged.get("origin"),
            )
        except (FactSourceError, InvalidOrigin) as exc:
            return {"error": str(exc)}
        return report_for_model(report)

    graph = build_graph(
        chosen,
        resolved.max_turns,
        turn_budget_seconds=resolved.turn_timeout_seconds,
        context_turns=resolved.context_turns,
        max_context_chars=resolved.context_max_chars,
        checkpointer=build_checkpointer(resolved),
        metrics=metrics,
        local_tools={"analyze_transaction": analyze_transaction_tool},
    )
    runtime = Runtime(
        settings=resolved,
        planner=chosen,
        graph=graph,
        audit=AuditLog(resolved.audit_size),
        limiter=RateLimiter(resolved.rate_limit_per_min),
        sessions=SessionStore(resolved.session_ttl_seconds, resolved.session_max_count),
        ledger=ResumeLedger(resolved.audit_size),
        inflight=InFlight(),
        fact_source=fact_source,
        risk=None,  # 下面补;RiskService 读的是 runtime 引用
        risk_cache=ReportCache(resolved.risk_cache_size, resolved.risk_cache_ttl_seconds),
        risk_limiter=RateLimiter(resolved.risk_rate_limit_per_min),
        chains=chains,
        intel=intel,
        goplus=goplus,
        metrics=metrics,
        pending_since={},
    )
    runtime.risk = RiskService(runtime)
    holder["runtime"] = runtime
    return runtime


LOG_FILE = configure_logging()

app = FastAPI(title="JDID AI Agent", version=__version__)
app.state.runtime = build_runtime()

# 不需要鉴权的路径:探活与文档;其余(含 /metrics)在配置 key 后都要 X-API-Key
PUBLIC_PATHS = frozenset({"/healthz", "/docs", "/openapi.json", "/redoc"})


@app.middleware("http")
async def guard(request: Request, call_next):
    rt = _rt()
    if request.url.path not in PUBLIC_PATHS and rt.settings.service_api_key:
        provided = request.headers.get("x-api-key", "")
        if not secrets.compare_digest(provided, rt.settings.service_api_key):
            return _error(401, "unauthorized", "缺少或错误的 X-API-Key")

    length = request.headers.get("content-length")
    if length:
        try:
            too_large = int(length) > rt.settings.max_request_bytes
        except ValueError:
            too_large = False
        if too_large:
            return _error(
                413,
                "payload_too_large",
                f"请求体超过 {rt.settings.max_request_bytes} 字节",
            )
    return await call_next(request)


# ── 小工具 ──────────────────────────────────────────────────────────────
def _rt() -> Runtime:
    return app.state.runtime


def _sse(event: Event) -> str:
    """把事件序列化成一行 SSE:`data: {json}` + 空行。"""
    return f"data: {event.model_dump_json(exclude_none=True)}\n\n"


def _config(session_id: str) -> dict[str, Any]:
    """LangGraph 的会话配置:`thread_id` 就是我们的 session_id(断点续跑靠它)。"""
    return {"configurable": {"thread_id": session_id}}


def _error(status: int, code: str, message: str) -> JSONResponse:
    """状态码级别的拒绝:不要伪装成 SSE,客户端要能按 code 分支。"""
    return JSONResponse(status_code=status, content={"error_code": code, "error": message})


def _forget(rt: Runtime, session_id: str) -> None:
    """删掉一个会话的 checkpoint(过期/淘汰/作废时)。"""
    checkpointer = getattr(rt.graph, "checkpointer", None)
    if checkpointer is not None and hasattr(checkpointer, "delete_thread"):
        checkpointer.delete_thread(session_id)


def _sweep(rt: Runtime) -> None:
    """清掉过期与超额的会话;正在跑的不动。"""
    for session_id in rt.sessions.sweep(protect=rt.inflight.active()):
        _forget(rt, session_id)


def _pending_payload(snapshot: Any) -> dict[str, Any]:
    """从图的状态快照里取当前挂起的工具请求(没有就是空 dict)。"""
    for pending in getattr(snapshot, "interrupts", ()) or ():
        value = getattr(pending, "value", pending)
        if isinstance(value, dict):
            return value
    return {}


def _pending_request_id(snapshot: Any) -> str | None:
    request_id = _pending_payload(snapshot).get("request_id")
    return str(request_id) if request_id else None


def _check_limit(rt: Runtime, session_id: str) -> JSONResponse | None:
    """限流:/chat 与 /resume 共用同一个窗口。"""
    try:
        rt.limiter.check(session_id)
    except PolicyError as exc:
        return _error(429, "rate_limited", str(exc))
    return None


def _turn_body(
    rt: Runtime, session_id: str, message: str, context: dict[str, Any] | None = None
) -> dict[str, Any]:
    """新的一轮:换一个 turn_id,清掉上一轮的最终回答/错误。

    `context_turns <= 0`(默认)时连 history 一起清掉 —— 上一轮的工具结果不能
    被当成本轮现状。要保留多轮上下文时显式配 `DID_AI_CONTEXT_TURNS`。
    """
    body: dict[str, Any] = {
        "session_id": session_id,
        "message": message,
        "turns": 0,
        "pending": None,
        "final": None,
        "error": None,
        "guard_hits": 0,
        "turn_id": uuid4().hex[:12],
        "started_at": time.time(),
        "context": context,
    }
    if rt.settings.context_turns <= 0:
        body["history"] = []
    return body


# ── 流式翻译 ────────────────────────────────────────────────────────────
def _translate(rt: Runtime, chunk: dict[str, Any], session_id: str) -> Iterator[Event]:
    """把一个 LangGraph 的 `updates` 分片翻译成钱包认识的事件。

    `updates` 的形状是 `{节点名: 该节点返回的状态更新}`;`__interrupt__` 是特殊键,
    表示"图在这里挂起了,等钱包执行工具"。
    """
    for node, update in chunk.items():
        if node == "__interrupt__":
            # LangGraph 把挂起信息放在一个 Interrupt 对象里,`.value` 就是我们传的 payload
            payload = update[0].value if isinstance(update, (list, tuple)) and update else update
            trace_id = str(payload.get("trace_id") or "")
            rt.audit.record(
                session_id,
                "tool_request",
                tool=payload.get("tool"),
                detail={"kind": payload.get("kind")},
            )
            rt.metrics.inc(
                "agent_tool_call_total",
                tool=str(payload.get("tool")),
                kind=str(payload.get("kind")),
            )
            request_id = payload.get("request_id")
            if request_id:
                rt.pending_since[str(request_id)] = time.monotonic()
            # 每次挂起只打一次(这个分支对应 SSE 的 tool_request 事件)
            log_tool_request(
                session_id,
                trace_id,
                str(payload.get("tool")),
                payload.get("args"),
                str(payload.get("kind")),
            )
            yield Event(
                type="tool_request",
                tool=payload.get("tool"),
                kind=payload.get("kind"),
                args=payload.get("args"),
                request_id=request_id,
                trace_id=trace_id or None,
            )
            continue
        if not isinstance(update, dict):
            continue
        if update.get("error"):
            rt.audit.record(session_id, "error", detail={"error": update["error"]})
            rt.metrics.inc("agent_errors_total", code="turn_failed")
            # trace 由 _stream 统一补上(这里拿不到本轮 id)
            yield Event(type="error", error=str(update["error"]), error_code="turn_failed")
        if node == "request_tool":
            # 工具结果已经写进历史(说明钱包已经回来了)
            rt.audit.record(session_id, "tool_result", detail={"turns": update.get("turns")})
            if update.get("guarded"):
                rt.audit.record(session_id, "loop_guard", detail={"turns": update.get("turns")})


def _run(rt: Runtime, input_or_command: Any, session_id: str, trace_id: str) -> Iterator[Event]:
    """跑一次图,并把它产生的所有东西翻译成 SSE 事件。

    同时订阅两种流:
    - `updates`:节点返回的状态更新(用来发现 tool_request / error);
    - `custom` :节点里 writer() 推出来的内容(用来逐 token 发 text)。
    """
    streamed = False  # 本轮是否已经流过文本(避免和最终回答重复)
    try:
        for mode, chunk in rt.graph.stream(
            input_or_command, _config(session_id), stream_mode=["updates", "custom"]
        ):
            if mode == "custom":
                text = (chunk or {}).get("text")
                if text:
                    streamed = True
                    yield Event(type="text", text=text, trace_id=trace_id)
                continue

            for event in _translate(rt, chunk, session_id):
                event.trace_id = event.trace_id or trace_id
                if event.type == "tool_request":
                    # 这一轮到此为止(等钱包执行),下一轮的流式状态重置
                    streamed = False
                yield event

            # 没有流式文本(比如 FakePlanner)时,把最终回答整段发出去
            for node, update in chunk.items():
                if (
                    node == "plan"
                    and isinstance(update, dict)
                    and update.get("final")
                    and not streamed
                ):
                    rt.audit.record(session_id, "answer")
                    yield Event(type="text", text=update["final"], trace_id=trace_id)
    except PolicyError as exc:
        rt.metrics.inc("agent_errors_total", code="policy")
        yield Event(type="error", error=str(exc), error_code="policy", trace_id=trace_id)
    except Exception as exc:  # noqa: BLE001 - 未预期异常也要变成可读事件
        log_error(session_id, trace_id, exc)
        rt.audit.record(session_id, "error", detail={"error": type(exc).__name__})
        rt.metrics.inc("agent_errors_total", code="internal")
        yield Event(
            type="error",
            error="服务内部错误,请稍后重试(诊断信息已记录)。",
            error_code="internal",
            trace_id=trace_id,
        )
    yield Event(type="done", trace_id=trace_id)


def _stream(
    rt: Runtime,
    input_or_command: Any,
    session_id: str,
    trace_id: str,
    *,
    phase: str,
    ledger_request_id: str | None = None,
) -> Iterator[str]:
    """把 `_run` 的事件编码成 SSE,并在结束时记指标、释放会话锁、记录幂等回放。"""
    started = time.perf_counter()
    events: list[Event] = []
    try:
        for event in _run(rt, input_or_command, session_id, trace_id):
            events.append(event)
            yield _sse(event)
    finally:
        if phase == "chat":
            failed = any(event.type == "error" for event in events)
            rt.metrics.inc("agent_chat_total", status="error" if failed else "ok")
        rt.metrics.observe(
            "agent_turn_latency_ms", (time.perf_counter() - started) * 1000, phase=phase
        )
        if ledger_request_id:
            rt.ledger.record(ledger_request_id, events)
        rt.inflight.leave(session_id)


# ── 端点 ────────────────────────────────────────────────────────────────
@app.get("/healthz")
def healthz() -> dict[str, Any]:
    """健康检查:顺便告诉调用方现在用的是哪种规划器与会话存储。"""
    rt = _rt()
    return {
        "ok": True,
        "version": __version__,
        "planner": type(rt.planner).__name__,
        "tools": len(TOOLS),
        "model": rt.settings.model or None,
        "checkpointer": type(getattr(rt.graph, "checkpointer", None)).__name__,
        "sessions": len(rt.sessions),
        "riskSource": rt.settings.risk_source,
        "logFile": str(LOG_FILE),
    }


@app.get("/risk/chains")
def risk_chains() -> dict[str, Any]:
    """当前启用并可用于分析的链。`has_metadata=false` 表示拿不到验证状态,报告会降级。"""
    return {"chains": describe_chains(_rt().chains)}


@app.get("/risk/intel")
def risk_intel() -> dict[str, Any]:
    """本地情报库状态:是否可用、标签/危险地址条数、各来源的同步时间与 ETag。"""
    stats = _rt().intel.stats()
    goplus = _rt().goplus
    stats["goplus"] = {
        "enabled": goplus is not None,
        "mode": (
            None if goplus is None else ("authenticated" if goplus.authenticated else "anonymous")
        ),
    }
    return stats


@app.get("/risk/intel/lookup")
def intel_lookup(address: str, chain_id: int = 1) -> dict[str, Any]:
    """查一个地址在本地情报库里的状态(调试/命令行用):是否命中、原因、来源、标签。"""
    rt = _rt()
    hit = rt.intel.flag(address, chain_id)
    label = rt.intel.label(address, chain_id)
    return {
        "address": address.lower(),
        "chain_id": chain_id,
        "flagged": hit is not None,
        "reason": hit.reason if hit else None,
        "source": hit.source if hit else None,
        "label": label.name if label else None,
    }


@app.post("/risk/analyze", response_model=None)
def risk_analyze(req: AnalyzeRequest, request: Request) -> JSONResponse:
    """分析一笔交易(已上链 `tx_hash` 或待签 `unsigned_tx`):取证 → 规则 → 报告。

    数据缺失时报告 verdict 是 `unknown`,不是 `low` —— 这是产品底线。
    待签交易没有回执/日志,只能看 calldata 与当前链上状态,因此需要 rpc 数据源。
    """
    rt = _rt()
    # 限流只在配了 service_api_key(即对外服务)时启用,本地调试不限
    if rt.settings.service_api_key:
        try:
            rt.risk_limiter.check(request.client.host if request.client else "unknown")
        except PolicyError as exc:
            rt.metrics.inc("agent_errors_total", code="rate_limited")
            return _error(429, "rate_limited", str(exc))

    try:
        report, cached = rt.risk.analyze_cached(
            tx_hash=req.tx_hash,
            unsigned_tx=req.unsigned_tx,
            chain_id=req.chain_id,
            origin=req.origin,
        )
    except TxNotFound as exc:
        rt.metrics.inc("agent_errors_total", code="tx_not_found")
        return _error(404, "tx_not_found", str(exc))
    except UnsignedRequiresRpc as exc:
        rt.metrics.inc("agent_errors_total", code="unsigned_requires_rpc")
        return _error(400, "unsigned_requires_rpc", str(exc))
    except SourceUnavailable as exc:
        rt.metrics.inc("agent_errors_total", code="source_unavailable")
        return _error(503, "source_unavailable", str(exc))
    except UnsupportedChain as exc:
        rt.metrics.inc("agent_errors_total", code="unsupported_chain")
        return _error(400, "unsupported_chain", str(exc))
    except InvalidOrigin as exc:
        rt.metrics.inc("agent_errors_total", code="invalid_origin")
        return _error(400, "invalid_origin", str(exc))
    except FactSourceError as exc:
        rt.metrics.inc("agent_errors_total", code="invalid_tx_hash")
        return _error(400, "invalid_tx_hash", str(exc))

    return JSONResponse(
        report.model_dump(mode="json"),
        headers={"X-Risk-Cache": "off" if req.unsigned_tx else ("hit" if cached else "miss")},
    )


@app.get("/metrics")
def metrics() -> PlainTextResponse:
    """Prometheus 文本格式:每轮请求、工具耗时、token、护栏命中、错误分类。"""
    return PlainTextResponse(_rt().metrics.render(), media_type="text/plain; version=0.0.4")


@app.get("/audit")
def audit_entries() -> list[dict[str, Any]]:
    """调试用:看最近发生过什么(只含事件/工具/数据类别)。"""
    return [
        {"at": e.at, "session": e.session_id, "event": e.event, "tool": e.tool, "detail": e.detail}
        for e in _rt().audit.entries()
    ]


@app.post("/chat", response_model=None)
def chat(req: ChatRequest) -> StreamingResponse | JSONResponse:
    """用户说一句话。可能直接回答,也可能要求钱包执行一个工具。"""
    rt = _rt()
    limited = _check_limit(rt, req.session_id)
    if limited is not None:
        return limited

    status = rt.sessions.begin(req.session_id)

    # 先占住会话锁,再删线程:反过来的话,可能把一个正在 resume 的线程删掉
    # (检查时它还挂着,删除时已经开跑)。
    if not rt.inflight.enter(req.session_id):
        return _error(409, "busy", "上一轮还在处理中,请稍后再试")

    try:
        if status is SessionStatus.EXPIRED:
            _forget(rt, req.session_id)
        _sweep(rt)
        # 上一轮还挂着一个没完成的工具请求:新一轮对话作废它。
        # 提案在被执行前没有副作用,丢弃是安全的;不这样做会留下"僵尸挂起",
        # 下一次 /resume 会把新对话的状态写坏。
        snapshot = rt.graph.get_state(_config(req.session_id))
        if snapshot.next:
            stale = _pending_payload(snapshot).get("request_id")
            if stale:
                rt.pending_since.pop(str(stale), None)
            _forget(rt, req.session_id)
    except Exception:
        rt.inflight.leave(req.session_id)
        raise

    context = req.context.model_dump(mode="json", exclude_none=True) if req.context else None
    body = _turn_body(rt, req.session_id, req.message, context)
    trace_id = str(body["turn_id"])
    rt.audit.record(req.session_id, "chat", detail={"chars": len(req.message)})
    log_chat(req.session_id, trace_id, len(req.message))
    return StreamingResponse(
        _stream(rt, body, req.session_id, trace_id, phase="chat"),
        media_type="text/event-stream",
    )


@app.post("/resume", response_model=None)
def resume(req: ResumeRequest) -> StreamingResponse | JSONResponse:
    """钱包把工具结果/用户决定送回来,图从断点继续。"""
    rt = _rt()
    limited = _check_limit(rt, req.session_id)
    if limited is not None:
        return limited

    status = rt.sessions.begin(req.session_id)
    if status is SessionStatus.EXPIRED:
        _forget(rt, req.session_id)
        return _error(410, "session_expired", "会话已过期,请用新的 session_id 重新开始")
    _sweep(rt)

    # 幂等:同一个 request_id 的回放,不重新进图(也不重复计费)
    if req.request_id:
        replay = rt.ledger.get(req.request_id)
        if replay is not None:
            return StreamingResponse(
                (_sse(event) for event in replay), media_type="text/event-stream"
            )

    snapshot = rt.graph.get_state(_config(req.session_id))
    if not snapshot.next:
        return _error(409, "no_pending", "当前没有等待结果的工具调用")

    pending = _pending_payload(snapshot)
    pending_request_id = str(pending["request_id"]) if pending.get("request_id") else None
    if req.request_id and pending_request_id and req.request_id != pending_request_id:
        return _error(409, "stale_request", "request_id 与当前挂起的调用不匹配")

    trace_id = str(snapshot.values.get("turn_id") or pending.get("trace_id") or uuid4().hex[:12])
    if pending_request_id:
        started_at = rt.pending_since.pop(pending_request_id, None)
        if started_at is not None:
            # 含钱包执行 + 用户确认的往返时间:写操作要按 kind="confirm" 过滤看
            rt.metrics.observe(
                "agent_tool_latency_ms",
                (time.monotonic() - started_at) * 1000,
                tool=str(pending.get("tool") or "unknown"),
                kind=str(pending.get("kind") or "unknown"),
            )

    if not rt.inflight.enter(req.session_id):
        return _error(409, "busy", "上一轮还在处理中,请稍后再试")

    decision: dict[str, Any]
    if req.approved is not None:
        # 写操作:用户点了确认/拒绝
        decision = {"approved": req.approved}
        if req.reason:
            decision["reason"] = req.reason
    else:
        # 读操作:直接回传数据
        decision = {"result": req.result}

    rt.audit.record(req.session_id, "resume", detail={"approved": req.approved})
    # 把钱包回传的内容完整记下来(排查"模型看到了什么"最直接的一条)
    log_resume(req.session_id, trace_id, decision)
    # 重置单轮计时:用户可能花几分钟才确认,不该算进上一段的 90 秒预算
    command = Command(resume=decision, update={"started_at": time.time()})
    return StreamingResponse(
        _stream(
            rt,
            command,
            req.session_id,
            trace_id,
            phase="resume",
            ledger_request_id=pending_request_id,
        ),
        media_type="text/event-stream",
    )
