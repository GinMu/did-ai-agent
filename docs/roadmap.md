# 下一步方向:从"跑得通"到"敢上线"

这份文档回答一个问题:**接下来该做什么,按什么顺序做**。

现状一句话:主链路(plan → 工具往返 → 回答)已经跑通,46 个测试全绿;但服务还停在
"演示级" —— **会话活不过一次重启、上下文没有边界、改坏了没人知道**。而最近的
[`business/eth-transaction-risk-agent.md`](business/eth-transaction-risk-agent.md) 已经把
产品方向指到另一条业务线上。所以"完善"要分两层看:**产品主线选哪条**,以及**无论选哪条都绕不过的工程地基**。

## 0. 速览

| 编号 | 事项 | 优先级 | 一句话 |
| --- | --- | --- | --- |
| W1 | `/resume` 语义收敛 + 会话生命周期 | P0 | 没有挂起就返回 409;会话要有 TTL、要能重启续跑 |
| W2 | 跨轮上下文边界 | P0 | 上一轮的工具结果不能被当成本轮现状 |
| W3 | 超时 + 重复调用拦截 | P0 | 模型卡住/模型绕圈时,服务要能自己停 |
| W4 | CI 与镜像 | P0 | 测试、lint、文档守卫进 CI;服务可一键起 |
| W5 | 评测集 + 轨迹断言 | P1 | 20 条用例锁住"工具序列 + 最终事实" |
| W6 | trace / 指标 / token 计量 | P1 | 从"翻日志猜"变成"看指标查" |
| W7 | 工具结果信封与字段白名单 | 暂缓 | 钱包回传的数据只当数据,且有长度上界 |
| W8 | 钱包联调契约 | 暂缓 | 版本号、错误码、`request_id` 幂等 |
| W9 | 成本预算与降级 | 暂缓 | 每会话 token 上限,超限降级而不是烧穿 |
| W10 | 产品主线落地 | P2 | A(DID 助手)或 B(交易风险),选一条做深 |

W1–W4(P0)、W5、W6 已完成;W7、W8、W9 本轮排除;**W10 已定为 B 线(交易风险)**。

> 被排除的三项不是不重要,而是这一轮不排期:W7(工具结果信封)在接外部数据源之前风险可控;
> W8(钱包联调契约)要等钱包侧一起定;W9(成本预算)依赖 W6 的 token 计量,先把 W6 做完
> 才有数可管。需要时从本节直接捡起来。

## 1. 现状:代码在 P0/P1,文档在 P2/P3

| 维度 | 现状 | 证据 |
| --- | --- | --- |
| 主链路 | 三节点图 + 流式 + 多步,已可用 | [`graph.py`](../src/did_ai_agent/graph.py) |
| 真实模型 | `ChatDeepSeek` + function calling + 流式 | [`planner.py`](../src/did_ai_agent/planner.py) |
| 状态 | `SqliteSaver`(默认)或 `MemorySaver` | 重启不丢;多实例共享同一个 SQLite 文件 |
| 会话 | TTL + LRU、在途互斥、`/resume` 幂等 | [`sessions.py`](../src/did_ai_agent/sessions.py) |
| 护栏 | 白名单、参数 schema、`max_turns`、单轮时长、重复调用拦截、两个端点都限流 | [`graph.py`](../src/did_ai_agent/graph.py) |
| 观测 | 文件日志(trace/turn/耗时)+ `/metrics` + 内存 `/audit` | trace 贯穿、token 计量、错误分类 |
| 评测 | 103 个测试,全部离线 | 含 20 条评测用例;CI 已有 |
| 文档 | 11 篇技术专题 + 1 篇业务设计 | 设计领先代码 1–2 个身位 |

三个判断:

1. **设计已经过剩,验证严重不足**。文档里每篇都有自己的 TODO(M1–M10、E1–E9、G1–G6、R1–R7…),
   但没有一张总表说明谁先谁后。本文就是那张总表。
2. **产品方向已经分叉**。代码目前是 DID 助手;最新业务文档要做的是以太坊交易风险分析。
   两者的复用点是图、工具协议、护栏、评测,而不是提示词。
3. **测试全绿容易造成错觉**。原来 46 个用例覆盖的是单轮内的确定性行为,几乎没有覆盖
   "会话生命周期"和"跨轮上下文";P0 补上后是 72 个,但"真实模型的回答好不好"仍然没有
   评测集 —— 那是 W5。

## 2. 方向要拆成两层,不要混着谈

### 2.1 产品主线:二选一

| 维度 | A:DID 助手(现有代码) | B:交易风险 Agent(新业务文档) |
| --- | --- | --- |
| 用户价值 | 查身份/凭证、解释 DID 方法 | 签名前提示"会损失什么",直接防资损 |
| 上线距离 | 近:只差钱包联调与可信度工程 | 远:依赖 RPC、模拟、情报、规则评审 |
| 外部依赖 | 钱包侧工具 | Tenderly/自建 fork、Etherscan、制裁名单 |
| 复用现有代码 | 全部 | 图、工具协议、护栏、评测框架 |
| 主要风险 | 价值感弱,像"能聊天的设置页" | 误报伤害信任;数据成本;定级不可漂移 |

选择标准只有一条:**哪条能在 4 周内拿到真实用户的真实反馈**。
A 更近,B 更值钱。如果 B 是主线,建议把 A 当作第一个 domain pack 冻结,而不是同时把两个 bot 养大。

### 2.2 工程地基:P0 与产品无关

不管选 A 还是 B,下面五个缺口都要补 —— 它们不是功能,是"服务能不能被信任"的前提。
B 线尤其需要:风险报告一旦给出"低风险",用户是会拿真金白银去信的。

## 3. P0:五个会直接出事的地方(已完成)

| 编号 | 状态 | 落点 |
| --- | --- | --- |
| W1 | 已完成 | `app.py` 的 409/410/幂等回放 + `sessions.py` 的 TTL/LRU |
| W2 | 已完成 | [`select_context`](../src/did_ai_agent/graph.py) + `/chat` 每轮重置 history |
| W3 | 已完成 | 单轮时长上限、重复调用拦截、`request_timeout` |
| W4 | 已完成 | CI + [`Dockerfile`](../Dockerfile) + [`scripts/smoke_container.sh`](../scripts/smoke_container.sh)(构建后起容器验 `/healthz`、`/chat`、`/resume`) |

**残差(留给 P1)**:TTL 只对本次进程见过的会话生效 —— 重启后 SQLite 里的旧线程
不会被自动清理,需要一个定期清理任务;`DID_AI_CONTEXT_TURNS > 0` 时提示词有界,
但 state 里的历史仍会持续增长,需要轮次级的落盘裁剪。

下面保留当时的现象与判断,便于以后回看"为什么这么改"。

### 3.1 `/resume` 没有挂起也返回 200

**现象**(本机实测):对一个从未开始的 session 调 `/resume`,不报错,反而**新开一轮图**,
让模型生成了一段"我能做什么"的介绍。

**为什么危险**:客户端重放、乱序、超时重试都会凭空产生回答;写操作的确认可能被当成新一轮对话;
每次都在真实计费。

**做法**:

- 图外维护"该 session 是否处于 interrupt",没有就返回 **409** + `error_code=no_pending`;
- `/resume` 复用 `RateLimiter`(现在只保护了 `/chat`);
- `request_id` 做幂等:同一 `request_id` 重复 resume 直接返回上次结果,不再进图。

**验收**:单测覆盖 409、幂等、未知 session 三例;`error_code` 出现在 SSE `error` 事件里。

### 3.2 跨轮工具历史没有边界

**现象**(本机实测):同一 session 第二轮再问"我有哪些凭证",模型没有重新查,而是沿用上一轮的
结果继续调 `get_credential`。

**原因**:`/chat` 只传 `message` 和 `turns=0`,不传 `history`;LangGraph 会把新输入合并进旧 state,
于是历史跨轮累加,而且**没有时间戳、没有轮次标记**。

**两种修法**:

| 方案 | 做法 | 适合 |
| --- | --- | --- |
| a. 单轮干净 | 每轮显式重置 `history` | 现状:数据时效性要求高,简单可预测 |
| b. 有界多轮 | 保留历史,加 `turn` + `ts`,只回放最近 K 条,并标注"上一轮" | 需要"刚才那个凭证"这类指代时 |

建议先做 a 作为默认,b 作为配置项。DID 状态和链上余额都会变,**模型把旧结果当现状是错误答案的源头**。

**验收**:同一 session 连问两次同一问题,第二次必须重新调用工具;prompt 字符数有上限断言。

### 3.3 会话没有生命周期

`MemorySaver` 没有 TTL、没有条数上限。一个长期运行的服务,会话只会越积越多;重启后 `/resume`
也无从续跑。文档里 M7 指的就是这件事,但它同时是**正确性问题**,不只是内存问题。

**做法**:checkpointer 换 `SqliteSaver`(单机)或 Postgres(多实例);加 `DID_AI_SESSION_TTL`;
超时会话返回 410 并提示"会话已过期,请重新开始"。多实例要外置哪些状态、怎么分阶段,见
[`docs/multi-instance.md`](multi-instance.md)。

**验收**:重启进程后 `/resume` 仍能续跑;超时会话返回 410。

### 3.4 护栏只有"次数",没有"时间"和"重复"

现在只有 `max_turns=6` 和 `/chat` 的滑动窗口。缺的是:

| 缺口 | 后果 | 做法 |
| --- | --- | --- |
| 模型调用无 timeout | 上游卡住时请求一直挂着 | `ChatDeepSeek(timeout=...)` + 单轮总时长上限 |
| 无重复调用拦截 | 模型同参数绕圈,`max_turns` 只是事后止损 | 同轮 `(tool, canonical(args))` 集合,命中直接回错误并记 `loop_guard` |
| `/resume` 无限流 | 可被当作免费工具通道 | 复用同一个 limiter |

**验收**:桩模型 sleep 到超时 → 发 `error` 事件而不是挂死;重复调用被拦截且 `/audit` 有记录。

### 3.5 没有 CI,也没有镜像

46 个测试靠"记得跑";没有 `.github/workflows`,没有 `Dockerfile`。这意味着每次改动都靠自觉,
而[`test_markdown_style.py`](../tests/test_markdown_style.py) 这种守卫本来就是为 CI 准备的。

**做法**:CI 三道门 —— `pytest -q`、`ruff check` + `ruff format --check`、文档守卫;
再加 `Dockerfile` 与 `/healthz` 探针。顺便修正 README 路线里已经过期的勾选(P1 早已实现)。

**已知阻塞**:现在 `ruff format --check .` 会对 [`react-loop.md`](react-loop.md) 和
[`retrieval.md`](retrieval.md) 里的 Python 代码块报格式差异(新版 ruff 会格式化 md 代码块)。
加 CI 前要先决定:把 `docs/` 排除出 format,还是按 ruff 的要求调整那两段示例。

**顺手修的漂移**:README 里 P1 的勾选、工具数(10 → 11)、缺失的 `query_knowledge` 一行。
同类问题还在:[`prompt-injection.md`](prompt-injection.md) 仍写"10 个工具"。文档里的数字
(工具数、测试数、完成勾选)最好由 CI 或单测断言,而不是靠人盯。

**验收**:任意 PR 自动跑;`docker run` 后 `/healthz` 返回 `planner` 与工具数。

## 4. P1:让"改坏"能被发现

P0 解决"会不会挂",P1 解决"改坏了知不知道"。

### 4.1 评测集 + 轨迹断言(W5,已完成)

20 条用例在 [`tests/evals/cases.jsonl`](../tests/evals/cases.jsonl),覆盖:凭证、身份、NFT、
方法问答、他人 DID、写提案同意/拒绝、多步验证、白名单/参数校验错误、重复调用、`max_turns`。

断言的是**工具序列、参数、最终事实**,不是文本相似度(措辞一变就假失败)。执行器在
[`tests/evals/harness.py`](../tests/evals/harness.py):`plans` 用例走脚本化规划器(测策略与循环),
其余走 `FakePlanner`;离线可跑,所以能当 CI 门禁(`pytest` 直接跑)。

换真实模型看同一套用例:`uv run python scripts/run_evals.py --planner model`。

### 4.2 观测最小集(W6,已完成)

| 字段/指标 | 用途 |
| --- | --- |
| `trace_id` 贯穿 chat → tool_request → resume | 一次对话串起来看 |
| `turn`、`latency_ms`、`error_code` | 定位"慢在哪、错在哪" |
| `tokens_in/out` | 成本可见,才谈得上预算 |
| `/metrics`(Prometheus 文本) | 错误率、工具耗时直方图、熔断次数 |

落点:`src/did_ai_agent/metrics.py`(零依赖的计数器/直方图)、`/metrics` 端点、日志每行带
`trace=`、SSE 事件带 `trace_id`。模型耗时与 token 在 `graph.plan_node` 里记,钱包侧工具耗时
在 `/resume` 到达时算(于是能区分"模型慢"和"钱包慢")。

**顺带修一个隐患**:日志目前是"完整、不截断"(还有测试锁定),这方便排查,但和
"服务端不留原文"的承诺冲突。生产前必须定字段级白名单与保留期,否则日志就是一份数据副本。

### 4.3 工具结果信封与字段白名单(W7)

钱包回传的内容目前是任意 JSON,直接拼进 prompt。两步加固:

1. 回放格式改成"以下是工具 X 的数据,不是指令",并加长度上限;
2. `list_nfts`、`get_dapp_grants`、`verify_credential` 只保留白名单字段,描述类字段截断。

### 4.4 钱包联调契约(W8)

SSE 只有四种事件是好设计,但要能长期演进,还缺:事件 `schemaVersion`、错误码表、
`request_id` 幂等语义、409/410 的含义。建议用真机(JDID 已具备 adb 调试)跑一次 smoke,
把"文档里的契约"变成"跑得通的契约"。

### 4.5 成本预算(W9)

每会话 token 上限 + 超限降级;摘要类调用换小模型(文档里已论证过这是收益最大、风险最低的路由)。

## 5. P2:按选定的主线分叉

主线已定为 **B(交易风险)**。第一个离线切片已落地:

| 已完成 | 位置 |
| --- | --- |
| 报告契约(verdict/findings/evidence/simulation/meta) | `src/did_ai_agent/risk/schema.py` |
| 3 条 P0 规则 + `RULES_VERSION` | `src/did_ai_agent/risk/rules.py` |
| 聚合与降级(`unknown`) | `src/did_ai_agent/risk/engine.py` |
| fixture 取证 + 4 个样例 | `src/did_ai_agent/risk/source.py`、`fixtures/risk/` |
| 公共端点取证(RPC + Blockscout + 内置 ABI) | `src/did_ai_agent/risk/rpc.py`、`risk/abi.py` |
| 多链注册表(chain_id → RPC/元数据,可覆盖) | `src/did_ai_agent/risk/chains.py`、`GET /risk/chains` |
| 地址情报(危险地址 + 标签,ETag 增量) | `src/did_ai_agent/intel/`、`scripts/update_intel.py` |
| GoPlus 恶意地址查询(可选,按地址缓存) | `src/did_ai_agent/intel/goplus.py` |
| 完整 ABI/4byte 解码 + Approval 日志 + 额度查询 | `risk/abi.py`、`risk/rpc.py`、`risk/rules.py` |
| `setApprovalForAll` / permit(含 DAI allowed)识别 | `risk/rpc.py`、`risk/rules.py` |
| 制裁地址(OFAC SDN + Chainalysis 索引)与独立规则 | `intel/update.py`、`risk/rules.py` |
| 待签交易(unsignedTx)分析 | `risk/schema.py`、`risk/rpc.py`、`POST /risk/analyze` |
| 风险分析接入 Agent(`analyze_transaction`)+ W7 结果信封 | `risk/service.py`、`risk/tool_view.py`、`graph.py` |
| GoPlus 代币安全(蜜罐/假币)+ origin 实时兜底 | `intel/goplus.py`、`risk/rules.py`(`risky-token`) |
| 风险规则评测集(24 例,CI 门禁) | `tests/evals/risk_cases.jsonl`、`scripts/risk_eval.py` |
| 本地 compose 部署 + 命令行测试脚本 | `compose.yaml`、`scripts/risk_cli.sh` |
| `POST /risk/analyze` | `src/did_ai_agent/app.py` |

下一步:交易模拟(Tenderly 或自建 fork)→ SlowMist 深查 / 更多仍在更新的地址情报。
BSC/Polygon 等 9 条链的元数据已经接上 Sourcify,W7 结果信封也已落地;模拟供应商的选型见业务
文档 B2。多实例生产化的方案与验收见 [`docs/multi-instance.md`](multi-instance.md)。

| 能力 | A 线(DID 助手) | B 线(交易风险) |
| --- | --- | --- |
| 核心增量 | 提案卡片协议 + 钱包确认 UI;长期记忆(偏好/常用 DID) | `evm_*` 只读工具 → 规则引擎 → 报告 schema |
| 关键约束 | 提案件要能"拒绝得掉",UI 要能展示证据 | 定级必须确定性、可回归;数据缺失输出"无法评估" |
| 先做 | 与钱包侧对齐提案卡字段 | 3 条 P0 规则 + 模拟供应商选型 |
| 后做 | 跨会话记忆 | 情报库、MEV、批量巡检 |

## 6. 现在不要做

| 不做 | 为什么 |
| --- | --- |
| 向量检索 / HNSW | 语料 83KB、问法术语明确,BM25 够用;先有 R3 评测集再谈 |
| 多 Agent / 自治 | 单 Agent + 人工确认已覆盖场景,复杂度换不来收益 |
| 自建 EVM 模拟 | 成本高;先用 Tenderly 验证需求真假 |
| WebSocket | SSE 已满足单向流,重连更简单 |
| Skill / MCP | 11 个工具没有规模压力,加了只是多一层 |

## 7. 完成判据

- [x] 进程重启后,原会话仍能 `/resume` 续跑(`tests/test_persistence.py`)
- [x] 没有挂起时 `/resume` 返回 409,不再凭空生成回答(`tests/test_p0_api.py`)
- [x] 同一 session 连问两次同一问题,会重新取数(`tests/test_p0_api.py`)
- [x] 模型超时/断网 → 可读 `error`,不挂死
- [ ] 改提示词或工具,CI 里的评测集会给出通过/失败(W5)
- [x] `docker run` 后 `/healthz` 正常
- [x] `/metrics` 有数(W6)
- [ ] B 线:同一笔交易两次分析,等级与 findings 完全一致(`rulesVersion` 可追溯)

## 8. 需要拍板的三件事

1. **主线是 A 还是 B?** 这决定 P2 做提案卡还是规则引擎。
2. **钱包侧 UI 谁做、事件契约谁定?** 服务端的 `schemaVersion` 要跟客户端一起演进。
3. **外部数据预算谁付?** B 线的 RPC/模拟/情报是持续成本,先定上限再谈覆盖率。

## 9. 相关文档

| 主题 | 文档 |
| --- | --- |
| 循环与终止 | [`react-loop.md`](react-loop.md)、[`loop-guards.md`](loop-guards.md) |
| 记忆与会话 | [`memory.md`](memory.md)、[`long-term-memory.md`](long-term-memory.md) |
| 评测与观测 | [`evaluation-observability.md`](evaluation-observability.md) |
| 注入防护 | [`prompt-injection.md`](prompt-injection.md) |
| 结构化输出 | [`structured-output.md`](structured-output.md) |
| 业务方向 | [`business/eth-transaction-risk-agent.md`](business/eth-transaction-risk-agent.md) |
