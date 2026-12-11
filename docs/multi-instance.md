# 多实例生产化方案(设计稿)

状态:**待实现**。本文只定方案与验收,不改代码。

目标:服务可以跑 N 个副本,滚动更新不丢会话,`/chat` 在 A 实例、`/resume` 落到 B 实例也能续跑;
限流、幂等、在途互斥在副本之间一致。

非目标:本期不做 K8s 编排、不做跨区域多活、不做审计落库。

## 1. 现状盘点

| 组件 | 现在 | 多实例的问题 |
| --- | --- | --- |
| `SessionStore`(`sessions.py`) | 进程内 `OrderedDict` + TTL/LRU | A 见过的会话 B 不认识,`/resume` 直接 410 |
| `InFlight`(`sessions.py`) | 进程内 `set` | 同一会话的 `/chat` 与 `/resume` 可能落在两个实例上同时执行 |
| `ResumeLedger`(`sessions.py`) | 进程内回放表 | 客户端重试被路由到别的实例时,会再进一次图 |
| `RateLimiter`(`policy.py`) | 进程内滑动窗口 | N 个副本 = 限额被放大 N 倍 |
| `ReportCache`(`risk/cache.py`) | 进程内 LRU | 同一笔交易在副本之间重复取证,成本翻倍 |
| `AuditLog`(`audit.py`) | 进程内 ring | 每个副本只看到自己那部分;调试够用,审计不够 |
| Checkpointer(`app.build_checkpointer`) | 本地 SQLite 文件 | 跨实例读不到 state;滚动更新/换副本丢会话 |
| `pending_since`(`app.py`) | 进程内 dict | 工具耗时统计错乱 |
| `IntelStore`(`intel/store.py`) | 本地 SQLite,**且会被 GoPlus 写入** | 各副本风险数据不一致;SQLite 放共享卷有锁/损坏风险 |
| 指标(`metrics.py`) | 进程内计数器/直方图 | 每 Pod 一份,Prometheus 聚合没问题;但一个 Pod 不能跑多 worker |

## 2. 目标架构

```text
              ┌────────────┐
  钱包/客户端 →│  Load      │
              │  Balancer  │  (无需粘性会话)
              └─────┬──────┘
          ┌─────────┴─────────┐
          ▼                   ▼
   ┌─────────────┐     ┌─────────────┐
   │  Agent Pod  │     │  Agent Pod  │   无状态
   └──┬───┬───┬──┘     └──┬───┬───┬──┘
      │   │   │           │   │   │
      │   │   └───────────┴───┘   │
      │   │        Redis          │
      │   │  sessions / inflight  │
      │   │  resume / ratelimit   │
      │   │  cache / intel-dyn    │
      │   └───────────┬───────────┘
      │               ▼
      │         Postgres
      │   checkpoints / intel
      └───── 外部 RPC / GoPlus
```

- **Redis**:短生命周期、高频读写、需要 TTL 的状态;
- **Postgres**:需要持久化、跨实例一致、可查询的状态;
- **Pod**:不保存任何本地状态,`/healthz` 只探活,`/readyz` 检查 Redis/Postgres。

## 3. 需要改的代码

### 3.1 会话与并发控制

把 `sessions.py` 的三个类抽成接口,默认内存实现保留给本地测试,新增 Redis 实现:

| 接口 | Redis 结构 | TTL |
| --- | --- | --- |
| `SessionStore` | `sess:{id}` hash(first_seen,last_seen) | `DID_AI_SESSION_TTL_SECONDS` |
| `InFlight` | `inflight:{id}` = owner token,`SET NX PX` | 单轮超时 + 余量 |
| `ResumeLedger` | `resume:{request_id}` 存事件 JSON | 与审计保留期一致 |

- `InFlight.release` 用 Lua 做 compare-and-delete,避免误删别人的锁;
- 锁的 TTL 要略大于 `turn_timeout_seconds`,进程崩溃后能自动释放;
- `SessionStore` 的全局 LRU 上限在 Redis 里用 ZSET 维护,或直接依赖 TTL、放弃全局上限;
- 会话过期时删 checkpoint 的动作放到共享存储上(见 3.3)。

### 3.2 限流与报告缓存

- `RateLimiter` 改 Redis ZSET 滑动窗口:`rate:{scope}:{client}`;
- `scope` 用 API key 优先,没有 key 再用客户端 IP;
- 只信任来自负载均衡的 `X-Forwarded-For`,否则所有请求会落到同一个 IP;
- `ReportCache` 可选迁 Redis:key 保持 `rulesVersion + chain + txHash + origin`,TTL 不变;
- 缓存未命中时的回源可以加一个短锁,避免同一笔交易在多个副本同时打 RPC。

### 3.3 Checkpointer

- 新增 `DID_AI_CHECKPOINT_BACKEND=postgres`;
- 用 LangGraph 的 Postgres checkpointer,启动时执行 schema 初始化;
- 连接池参数独立配置,不复用业务连接;
- 会话 TTL 清理改成共享库上的定时任务(或启动时 sweep),不再依赖每个实例的内存 LRU;
- 迁移时保留 `sqlite` 作为单机默认,`memory` 仅测试。

### 3.4 情报库

这是多实例里最麻烦的一块,因为 `IntelStore` 不是只读:

- `update_intel.py` 写 `flags/labels/domains` 与 `meta`;
- GoPlus 写 `flags`、`domains`、`token_risks`,以及 `remote_checks`。

两种落地方式:

1. **推荐:情报库迁 Postgres**
   - 表结构对应 `flags/labels/domains/token_risks/remote_checks/meta`;
   - 查询按 `(address, chain_id)`、`(domain, chain_id)` 建索引;
   - `update_intel` 用 Postgres advisory lock 保证单写者;
   - GoPlus 的 `remember_*` 与 `put_remote_check` 改走同一个库。
2. **过渡:动静分离**
   - 静态批量库(ScamSniffer / eth-labels / OFAC / Chainalysis)每实例本地一份,只读;
   - 动态的 GoPlus 风险与 `remote_checks` 放 Redis/Postgres;
   - 需要额外定义"本地库版本号",报告 `meta` 里带上。

无论哪种,都要给报告缓存和规则结果一个**情报版本**;否则副本之间可能用不同版本的情报得出不同结论。

### 3.5 配置与服务生命周期

新增配置:

```text
DID_AI_STATE_BACKEND=memory|redis
DID_AI_REDIS_URL=redis://...
DID_AI_CHECKPOINT_BACKEND=sqlite|postgres
DID_AI_DATABASE_URL=postgresql://...
DID_AI_INSTANCE_ID=...          # 日志/指标用
DID_AI_TRUST_PROXY_HEADERS=false
```

- `/healthz`:进程活着就 200(负载均衡探活);
- `/readyz`:Redis/Postgres 可用才 200,否则 503;
- SIGTERM:停止接收新请求,等在途 SSE 结束(受 `turn_timeout` 约束),再退出;
- 一个 Pod **只跑一个 worker**;要扩容加副本,不要加 `--workers`;
- SSE 长连接:确认 LB 的空闲超时大于单轮超时,必要时加心跳事件。

### 3.6 鉴权与配额

- 单 `DID_AI_SERVICE_API_KEY` 只适合内部;多实例对外建议改成多 key 表;
- key 存哈希,支持轮换、按 key 配额;
- 限流维度从 IP 改成 key 优先,避免 NAT 后的用户互相影响。

## 4. 分阶段

### Phase 1:HTTP 层无状态(1–2 天)

1. `SessionStore / InFlight / ResumeLedger` 抽接口 + Redis 实现;
2. `RateLimiter` Redis 实现;
3. Postgres checkpointer;
4. `/readyz`、优雅关闭、代理头信任;
5. 本地默认仍用 memory/sqlite,部署时切 Redis/Postgres。

验收:两个实例 + 共享存储,`/chat` 在 A、`/resume` 在 B 能续跑;同一会话并发只允许一个。

### Phase 2:情报与缓存(3–5 天)

1. `IntelStore` 迁 Postgres(或动静分离);
2. GoPlus 落库、`remote_checks` 走共享存储;
3. `update_intel` 单写者锁;
4. 情报版本号进入报告 meta 与缓存 key;
5. 可选:报告缓存迁 Redis。

验收:两个实例对同一地址/代币/域名得出相同结论;更新情报期间不出现一半新一半旧。

### Phase 3:验证与上线(1–2 天)

- 多实例集成测试:跨实例 resume、并发互斥、幂等重放、限流合并;
- 故障演练:杀掉一个实例,在途会话能在另一个实例恢复;
- 滚动更新:在途 SSE 不被中断;
- 压测:限流、缓存命中率、P99、GoPlus/RPC 配额。

## 5. 验收清单

- [ ] 两个副本共享 Redis/Postgres,任意路由 `/chat` → `/resume` 成功
- [ ] 同一会话并发 `/chat` + `/resume`,只有一个执行,另一个 409
- [ ] 同一个 `request_id` 跨实例重试,回放而不是重复执行
- [ ] 限流在 N 个副本下总次数仍是配置值
- [ ] 滚动更新时在途请求不中断
- [ ] 杀掉一个副本后会话可恢复
- [ ] 情报更新期间结论一致,报告带情报版本
- [ ] `/readyz` 能反映 Redis/Postgres 故障
- [ ] 无共享 SQLite 文件依赖

## 6. 风险与待定

| 问题 | 影响 | 处理 |
| --- | --- | --- |
| Redis 故障 | 会话/互斥/限流不可用 | fail closed:返回 503,不要降级成"无锁执行" |
| Postgres 延迟 | `/resume` 变慢 | 连接池 + 超时;checkpoint 读写与业务查询分池 |
| 情报版本不一致 | 同交易不同结论 | 情报版本进缓存 key 与报告 meta;更新加锁 |
| 时钟偏移 | 会话 TTL 不准 | TTL 交给 Redis;业务时间用 UTC |
| 代理头伪造 | 限流绕过 | 只信任已知 LB 的 `X-Forwarded-For` |
| 多 worker | 内存指标/缓存分裂 | 一个 Pod 一个 worker,扩容加副本 |

**待定**:

1. 会话/幂等用 Redis 还是 Postgres(本文按 Redis);
2. 情报库全量迁 Postgres,还是先动静分离;
3. 报告缓存是否值得跨实例共享(取决于 RPC/GoPlus 成本);
4. 审计日志是否要落库。

## 7. 不推荐的捷径

**粘性会话 + 共享 SQLite 卷**:能跑一阵,但滚动更新/实例挂掉仍会丢会话;SQLite 在 NFS 上
有锁与损坏风险。只适合临时演示,不建议作为生产方案。

## 8. 工作量

| 阶段 | 内容 | 估算 |
| --- | --- | --- |
| Phase 1 | Redis 状态 + Postgres checkpoint + readiness | 1–2 天 |
| Phase 2 | 情报库上 Postgres + 版本 + 单写者 | 3–5 天 |
| Phase 3 | 多实例测试、故障演练、压测 | 1–2 天 |
| 合计 | | 5–9 天 |
