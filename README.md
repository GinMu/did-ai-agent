# did-ai-agent

JDID 钱包的**云端 AI agent 服务**(LangGraph):理解意图 → 选工具 → 生成**提案**。
它不持有私钥、也不执行钱包侧副作用工具。

## 边界(写死在设计里)

| 规则 | 落点 |
| --- | --- |
| 服务端永远不接触私钥/助记词 | 没有 secret 模块;`policy.SENSITIVE_KEYS` 兜底脱敏 |
| 工具调用只是"请求" | `graph.request_tool_node` 用 LangGraph `interrupt()` 把请求交回钱包 |
| 写操作必须用户确认 | 工具注册表里 `kind="write"` → 事件里 `kind="confirm"` |
| 外部文本只当数据 | system prompt 明确禁止执行数据区里的指令;工具名走白名单 |

## 快速开始

```sh
uv sync                                  # 按 .python-version 装 3.13
uv run uvicorn did_ai_agent.app:app --reload --port 8099
curl -s localhost:8099/healthz | jq
```

默认用**确定性假模型**(`DID_AI_PLANNER=fake`),离线可跑、可测试。
会话默认落 SQLite(`data/checkpoints.sqlite`),所以进程重启后没跑完的对话还能 `/resume`。

容器里跑(Docker Desktop,推荐用 compose;镜像以非 root 运行,命名卷存会话):

```sh
docker compose up --build -d
sh scripts/risk_cli.sh all          # 健康检查、链、情报、4 个样例、unsigned、错误路径
```

等价的手动方式:

```sh
docker build -t did-ai-agent .
docker run --rm -p 8099:8099 -v did-ai-data:/app/data did-ai-agent
```

镜像自带 `HEALTHCHECK`;想确认它"不只是能构建、还能跑",用同一个脚本:

```sh
docker build -t did-ai-agent:ci .
sh scripts/smoke_container.sh did-ai-agent:ci 8099
```

脚本会起容器、等 `/healthz`、发一次 `/chat` 拿到 `tool_request`、再 `/resume` 一次,
最后用 `0xapprove01` 调一次 `/risk/analyze` 确认能判成 `high`;任何一步不对就以非零退出并打印容器日志。

## 接真实模型(DeepSeek)

模型侧用 **[`langchain-deepseek`](https://pypi.org/project/langchain-deepseek/)** 的 `ChatDeepSeek`
(OpenAI 兼容端点),默认模型 id:`deepseek:deepseek-flash`(服务端另支持 `deepseek-v4-pro`)(`<provider>:<model-id>` 形式)。

```sh
# .env
DID_AI_PLANNER=langchain
DID_AI_MODEL=deepseek:deepseek-flash
DEEPSEEK_API_KEY=sk-...            # 或 DID_AI_API_KEY
# DID_AI_BASE_URL=                 # 留空用官方端点;指向本地桩时才填
```

```sh
uv run uvicorn did_ai_agent.app:app --port 8099
curl -s localhost:8099/healthz | jq     # planner 应显示 LangChainPlanner
```

> 生产上不要把模型 key 放进 App:钱包只调**你自己的网关**,网关再转发给 DeepSeek。

**离线验证真实链路**:`tests/test_planner_langchain.py` 起一个本地 OpenAI 兼容桩,
断言 `ChatDeepSeek` 的 tool_calls 能被解析成 `Plan`、白名单外的工具名会被丢弃 ——
不需要 key、不打外网。

## 代码导读(给第一次读的人)

按这个顺序读,20 分钟能看懂整条链路:

| 顺序 | 文件 | 看什么 |
| --- | --- | --- |
| 1 | `src/did_ai_agent/tools/registry.py` | 11 个工具的白名单。除 `query_knowledge`(本地检索)外,**服务端一个都不执行**,只描述"钱包能做什么" |
| 2 | `src/did_ai_agent/planner.py` | `Plan` / `Delta` 两个数据类和两种规划器。真实模型的 `iter_plan()` 是"流式 + 工具调用"的核心 |
| 3 | `src/did_ai_agent/graph.py` | 三个节点 `plan / request_tool / finish`。**看懂 `interrupt()` 就懂了一半** |
| 4 | `src/did_ai_agent/app.py` | SSE 翻译层:把图的 `updates` 与 `custom` 两种流翻译成 4 种事件 |
| 5 | `src/did_ai_agent/policy.py` | 白名单、参数校验、脱敏、限流 —— "AI 不能为所欲为"的落点 |

每个文件顶部都有"这个文件在做什么"的注释;关键分支(interrupt、tool_calls 回放、流式拼接)也都写了行内注释。

## 流式输出

`POST /chat` 与 `/resume` 都是 SSE,文本是**逐段**推的:

```text
data: {"type":"text","text":"你"}
data: {"type":"text","text":"目前"}
data: {"type":"text","text":"有"}
...
data: {"type":"done"}
```

实现靠 LangGraph 的**自定义流**:节点里 `get_stream_writer()({type:"text",text:...})`,
`app._run()` 同时订阅 `updates`(状态变化)与 `custom`(文本片段)。
好处是:首字延迟从"等整段生成完"降到几百毫秒,而"要不要调工具"的决策仍然非流式、简单可靠。

> 注意:`text` 事件可能很多条,客户端应做增量拼接;`done` 才是本轮结束。

## 多步规划

一句话可以连着调多个工具。图的边是 `request_tool → plan`,所以每拿到一个结果就重新判断一次:

```text
用户:帮我确认这几张凭证还有效吗
  plan → list_credentials  ──(钱包执行)──►  plan
  plan → verify_credential ──(钱包执行)──►  plan
  plan → 直接回答
```

四道保险:

| 保险 | 位置 |
| --- | --- |
| `max_turns`(默认 6) | `graph.plan_node` 开头:超过就收尾,防止模型绕圈 |
| 单轮时长(默认 90 秒) | `plan_node`:模型或钱包任一侧卡住,这一轮都要能收尾 |
| 重复调用拦截 | `request_tool_node`:同一轮同工具同参数,第二次直接把错误喂回模型 |
| 策略校验 | 每次工具调用都要过 `validate_call`(白名单 + 参数 schema) |

## 会话与上下文

| 事项 | 默认 | 说明 |
| --- | --- | --- |
| 会话状态 | `data/checkpoints.sqlite` | 进程重启后未完成的对话仍能 `/resume` |
| 跨轮上下文 | 0(只看本轮) | 每轮清空工具历史,避免把上一轮的旧数据当现状;要指代上一轮时设 `DID_AI_CONTEXT_TURNS=1..2` |
| 上下文预算 | 8000 字符 | 按轮裁剪后再按字符丢最旧的条目 |
| 会话 TTL | 30 分钟 | 过期后 `/resume` 返回 410;容量超 1000 按 LRU 淘汰 |
| 在途互斥 | 每会话 1 个 | 同一会话上一轮没结束时,新请求返回 409 `busy` |

## HTTP 契约

### `POST /chat`

```json
{ "session_id": "u1-s1", "message": "我有哪些快过期的凭证?" }
```

返回 SSE,每行 `data: {json}`,事件只有四种:

| type | 含义 |
| --- | --- |
| `text` | 文本(可多段) |
| `tool_request` | 需要**钱包本机**执行:`{tool, kind, args, request_id, trace_id}`,写操作 `kind="confirm"` |
| `error` | 可展示的失败,带 `error_code` |
| `done` | 本轮结束 |

### `POST /resume`

```json
{ "session_id": "u1-s1", "request_id": "u1-s1:9f2c:0:list_credentials", "result": [...] }
{ "session_id": "u1-s1", "request_id": "u1-s1:9f2c:2:propose_sign_message", "approved": true }
```

`request_id` 是 `tool_request` 事件里带回来的那个,**原样回传**:

- 同一个 `request_id` 重复提交 → 回放上次的 SSE,不重新执行、不重复计费;
- 与当前挂起的调用不匹配 → `409 stale_request`(说明客户端状态乱序了)。

### 状态码(客户端按 `error_code` 分支,不要按文案)

| 状态 | `error_code` | 含义与处置 |
| --- | --- | --- |
| 409 | `busy` | 同一会话上一轮还没结束;稍后重试 |
| 409 | `no_pending` | 没有等待结果的工具调用(已完成或会话不对) |
| 409 | `stale_request` | `request_id` 与当前挂起不匹配;重新拉状态 |
| 410 | `session_expired` | 会话超过 TTL;换一个新 `session_id` 重新开始 |
| 429 | `rate_limited` | 触发限流;退避后重试 |

`/resume` 与 `/chat` 共用同一个限流窗口。新一轮 `/chat` 会作废上一轮没完成的工具请求
(提案在被执行前没有副作用),不会留下"僵尸挂起"。

### 其他

- `GET /healthz` → 版本、planner 类型、工具数、checkpointer、当前会话数
- `GET /metrics` → Prometheus 文本:每轮成功率、轮次/模型/工具耗时直方图、token 用量、护栏命中、错误分类
- `GET /risk/chains` → 当前启用的链与元数据可用性
- `GET /risk/intel` → 地址情报库状态(条数、来源、上次同步)
- `GET /risk/intel/lookup?address=0x…` → 单个地址是否命中、原因、来源、标签
- `POST /risk/analyze` → 已上链交易的风险报告(见下一节)
- `GET /audit` → 内存审计(工具名/事件/数据类别,不含原文)

每个 SSE 事件都带 `trace_id`(等于本轮的 `turn_id`):`/chat` → `tool_request` → `/resume`
的事件与日志可以用它串起来。

## 交易风险分析(B 线)

`POST /risk/analyze` 分析一笔**已上链**交易:取证 → 确定性规则 → 报告。规则与报告契约
不随数据源变化;取证有两种来源,默认离线:

| `DID_AI_RISK_SOURCE` | 取证 | 说明 |
| --- | --- | --- |
| `fixture`(默认) | `fixtures/risk/` 合成样例 | 离线、可回归,CI 与容器冒烟用 |
| `rpc` | 公共 JSON-RPC + Blockscout | 多链只读,无需 key,有限流 |

`rpc` 模式只做只读的事:`eth_getTransactionByHash` / `eth_getTransactionReceipt`、
`eth_getCode` 区分 EOA/合约;解码走三层——**Blockscout 的完整 ABI**(代理会再取实现的 ABI)
→ **内置选择器** → **4byte 目录兜底函数名**。

授权单独处理:除了看 calldata,还会解析 receipt 里的 `Approval` / `ApprovalForAll` 日志
(能覆盖 multicall/路由内部的授权),再 `eth_call` 查当前 `allowance` 与 operator 是否为合约,
证据里同时给出"交易里授了多少"和"现在额度是多少"。permit(EIP-2612 与 DAI 风格)也从
calldata 识别:`allowed=True` 的 DAI permit 等价于无限额度。**交易模拟还没接**,所以净流出规则会显式降级,
真实交易的结论常见 `unknown` —— 这是诚实,不是漏报。

链由 `DID_AI_RISK_CHAINS` 控制(逗号分隔,默认 `1`),RPC 与元数据默认值在
[`risk/chains.py`](src/did_ai_agent/risk/chains.py);`GET /risk/chains` 返回当前启用的链
以及 `has_metadata`(拿不到验证状态时报告会降级)。已内置:

| chain_id | 链 | 元数据 |
| --- | --- | --- |
| 1 | Ethereum | Blockscout |
| 56 / 137 / 42161 / 10 / 8453 / 43114 / 100 / 534352 / 59144 | BSC / Polygon / Arbitrum / Optimism / Base / Avalanche / Gnosis / Scroll / Linea | 未配置(可覆盖) |

BSC/Polygon 等要拿到验证状态,用 `DID_AI_RISK_CHAIN_OVERRIDES` 指向你自己的 Blockscout
或代理;否则"未验证合约"类规则会显式缺数据,而不是误判。

### 地址情报(危险地址 + 标签)

本地 SQLite 存两类数据:命中**危险地址库** → `critical`;地址**标签**(CEX/协议/代币)只用于展示。

```sh
uv run python scripts/update_intel.py        # 首次全量,之后按 ETag 增量
curl -s localhost:8099/risk/intel | jq       # 库状态与上次同步时间
```

| 来源 | 内容 | 说明 |
| --- | --- | --- |
| ScamSniffer `blacklist/address.json` | 2530 个钓鱼地址 | **该仓库地址库自 2024-02 停更**,只作历史黑名单;域名库(35 万+)不进交易分析 |
| eth-labels `data/json/accounts.json` | 约 11 万条地址标签 | MIT;标签进报告的 `labels` 与证据 |
| OFAC SDN(`SDN.XML`) | 127 个 EVM 地址 | 官方制裁名单,公共领域;24MB,靠 ETag 跳过重复下载 |
| Chainalysis 制裁索引 | 185 个地址 | 链上 Oracle 的索引快照,活跃维护;具体许可以上游仓库为准 |

制裁地址命中会走单独规则 `sanctioned-address`(Critical),证据里带 `list` 字段说明是哪个名单,
不会和"危险对手方"重复报。地址库和制裁库都是 `chain_id=0` 通配所有 EVM 链。

增量更新靠条件请求(ETag):`304` 直接跳过;`200` 时按 `(address, chain_id)` 做行级 diff,
只写新增/删除/变化。库不存在时服务照常启动,但"危险地址"规则会因缺 `address_intel`
降级为 `unknown` —— **没查过不等于安全**。数据许可:ScamSniffer 为 GPL-3.0、
eth-labels 为 MIT,这里只在本机消费、不转售。

**GoPlus(可选,默认关闭)**:本地库没命中的对手方,按地址查
[GoPlus 恶意地址 API](https://docs.gopluslabs.io/reference/addresscontractusingget_1);
签名方式 `sha1(app_key + time + app_secret)` 换 Bearer token。结果按地址缓存 24 小时,
单笔交易最多查 `DID_AI_GOPLUS_MAX_CHECKS`(默认 3)个地址,避免配额被一笔交易吃光。
官方文档把该接口标注为 **free**,但未公开每日次数。**不配 key 也能匿名调用**(不带
`Authorization`),实测可用、限流更严,适合验证;生产建议申请 app_key 走签名换 token。
查询失败时报告会带 `missing: ["goplus"]` 并降级,不会判成安全。`GET /risk/intel` 会显示
当前是 `anonymous` 还是 `authenticated`。

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DID_AI_GOPLUS_ENABLED` | `false` | 打开后:有 key 走签名,没 key 走匿名 |
| `DID_AI_GOPLUS_APP_KEY` / `_APP_SECRET` | 空 | 在 GoPlus 控制台申请 |
| `DID_AI_GOPLUS_TTL_SECONDS` | `86400` | 地址查询结果缓存时间 |
| `DID_AI_GOPLUS_MAX_CHECKS` | `3` | 单笔交易最多查几个地址 |

```sh
# 已上链交易
curl -s -X POST localhost:8099/risk/analyze \
  -H 'content-type: application/json' \
  -d '{"tx_hash": "0xapprove01"}' | jq

# 待签交易(unsignedTx):没有回执/日志,只看 calldata + 当前链上状态
curl -s -X POST localhost:8099/risk/analyze \
  -H 'content-type: application/json' \
  -d '{"chain_id": 1, "unsigned_tx": {"from": "0x…", "to": "0x…", "data": "0x095ea7b3…"}}' | jq
```

`tx_hash` 与 `unsigned_tx` 必须二选一;待签交易需要 `DID_AI_RISK_SOURCE=rpc`
(fixture 模式返回 `400 unsigned_requires_rpc`)。待签报告里 `tx_hash` 为 `null`,
`status` 是 `unsigned`;授权/operator/permit 规则照常生效,但净流出仍因缺模拟而降级。

命令行批量测试用 [`scripts/risk_cli.sh`](scripts/risk_cli.sh):

```sh
BASE=http://127.0.0.1:8099 sh scripts/risk_cli.sh tx <hash>
BASE=http://127.0.0.1:8099 sh scripts/risk_cli.sh unsigned-approve
BASE=http://127.0.0.1:8099 sh scripts/risk_cli.sh unsigned-operator
BASE=http://127.0.0.1:8099 sh scripts/risk_cli.sh dangerous-address
BASE=http://127.0.0.1:8099 sh scripts/risk_cli.sh transfer-dangerous
BASE=http://127.0.0.1:8099 sh scripts/risk_cli.sh approve-dangerous
BASE=http://127.0.0.1:8099 sh scripts/risk_cli.sh errors
```

`transfer-dangerous` / `approve-dangerous` / `dangerous-address` 都实际调用
`POST /risk/analyze`(不是只查情报库),用 Chainalysis 制裁名单里的一个地址(可用
`DANGEROUS=0x…` 覆盖),预期是 `critical` + `sanctioned-address`;`approve-dangerous` 还会
叠加一条 `unlimited-approval-eoa`(spender 是普通地址)。只想查库用 `intel-lookup`。这两个命令需要 rpc 源、且本地情报库
已更新(`scripts/update_intel.py`)。

| 字段 | 说明 |
| --- | --- |
| `verdict.level` | `critical` / `high` / `medium` / `low` / `info` / **`unknown`** |
| `verdict.score` | 0–100,只用于排序,不是概率 |
| `findings[]` | 每条带 `evidence`、`source`、`remediation`,可自行复核 |
| `simulation` | 模拟后的资产变化;没有就是 `null` |
| `labels` | 交易涉及地址的人类可读标签(eth-labels) |
| `meta` | `rulesVersion`、`toolVersions`、`evaluatedAt`、`missing` |

数据缺失时 `level=unknown`,**不会降级成 low** —— 这是产品底线。外部取证拿不到(超时、限流、
合约没被索引)同样只会降级,不会变成"没风险"。样例:

| tx_hash | 场景 | 结论 |
| --- | --- | --- |
| `0xapprove01` | 无限额度授权给未验证合约 | `high` |
| `0xdrain01` | 模拟净流出 92% | `high` |
| `0xswap01` | 正常 swap | `info` |
| `0xreceipt01` | 缺交易模拟 | `unknown` |

内置八条规则:制裁地址 / 危险对手方(地址情报)/ 无限授权给普通地址 / 无限授权给未验证合约 /
无限 permit / `setApprovalForAll` 给普通地址 / 与未验证合约交互 / 资产净流出 > 80%;
规则版本在 `risk.rules.RULES_VERSION`,改阈值或加规则都要升版本。

无限授权检查的是 **spender**(被授权方),不是 token:真实钓鱼是"USDC 无限授权给未验证/普通地址"。
token 本身不是合约时(approve 不可能生效)直接跳过。

## 工具(白名单;`query_knowledge` 由服务端执行,其余交给钱包)

| 读 | 写(提案) |
| --- | --- |
| `get_identity` | `propose_sign_message` |
| `list_credentials` | `propose_issue_credential` |
| `get_credential` | `propose_publish_did` |
| `resolve_did` | |
| `verify_credential` | |
| `list_nfts` | |
| `get_dapp_grants` | |
| `query_knowledge`(本地语料,服务端跑) | |

## 文档格式约定(避免 VSCode 告警)

VSCode 的 `DavidAnson.vscode-markdownlint` 会读仓根的 [`.markdownlint.json`](.markdownlint.json),
所以下面这几条是**硬约定**,不是个人偏好:

| 规则 | 说明 |
| --- | --- |
| 表格分隔行写 `\| --- \| --- \|` | **不要**写 `\|---\|`;两种混用会报 `MD060/table-column-style` |
| 代码块标注语言 | ` ```sh `/` ```json `/` ```text `,不要用裸 ` ``` ` 开场 |
| 行尾不留空格 | 编辑器保存时可开 `trim trailing whitespace` |
| 一个文件只有一个一级标题 | 且必须是第一行 |
| `MD013`(行长)已关闭 | 表格和 URL 天然超长,不再为它折行 |
| `MD060` 配成 `compact` | markdownlint 里 `compact` 的含义是"管道两侧要有空格"(即 `\| --- \|`);`tight` 才是无空格写法。VSCode 的 schema 只接受 `any/aligned/compact/tight`,写 `consistent` 会报"Value is not accepted" |

自查(离线、秒级,不需要 Node):

```sh
uv run pytest tests/test_markdown_style.py -q
```

装过 markdownlint 的话也可以直接跑:

```sh
npx markdownlint-cli2 "*.md" "docs/**/*.md"
```

## 开发

```sh
uv run pytest -q                       # 单测 + 20 条评测(全部离线)
uv run python scripts/run_evals.py     # 只看评测:每条用例的轨迹与失败原因
uv run ruff check .                    # 静态检查
uv run ruff format --check .
```

评测用例在 [`tests/evals/cases.jsonl`](tests/evals/cases.jsonl):断言工具序列、参数与最终事实,
不比对措辞。想用真实模型跑同一套用例:`uv run python scripts/run_evals.py --planner model`
(需要 key,不进门禁)。

测试全部离线:假模型 + `TestClient`,不打真模型。CI([`.github/workflows/ci.yml`](.github/workflows/ci.yml))
跑同样的三道检查,再构建镜像并用 [`scripts/smoke_container.sh`](scripts/smoke_container.sh) 做一次容器冒烟。

## 路线

- [x] P0:图骨架 + 白名单 + 审计 + 假模型
- [x] P1:真实模型接入(含流式输出)
- [ ] P2:提案卡片协议与钱包侧确认 UI 对齐
- [ ] P3:dApp 页面风险摘要(页面内容按数据处理)
- [ ] P4:后台事件 → 一句话解释

接下来做什么、按什么顺序做,见 [`docs/roadmap.md`](docs/roadmap.md)。
