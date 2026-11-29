# RepoFix Control Plane & Agent Infra 架构说明（v5.0）

## 一、为什么从单机 CLI 升级为控制面 + 沙箱池？

原 v4.9.0 的核心优势是严谨的单任务 `AgentLoop`（受限工具接口、预算控制、防循环、冲突安全回滚、受限 Docker pytest 与 280+ 项回归测试），但在真实工程落地中存在三个典型瓶颈：

1. **同步阻塞与无多租户治理**：单进程 CLI 无法承载并发任务提交、租户限流、请求幂等防重和实时进度订阅；
2. **状态散落本地文件**：仅靠 `.repofix/trace.json` 无法做跨任务分页检索、聚合统计、乐观锁防重复消费与断线增量补发；
3. **沙箱冷启动与泄漏风险**：高并发场景下缺乏容器并发上限、预热机制与崩溃后的孤儿容器巡检回收（Reaper GC）。

---

## 二、参考的开源标杆与吸收的设计模式

| 开源参考项目 | 核心借鉴模块 | 在 RepoFix v5.0 中的工程落地 |
| --- | --- | --- |
| **All-Hands-AI / OpenHands** | Event-Sourced 状态流与控制面/执行面解耦 | `task_events` 单调递增 `seq` 持久化事件日志 + 控制面（FastAPI）与执行面（Worker + Sandbox）解耦 |
| **SWE-agent / mini-swe-agent** | SWE-bench 标准化评测协议与预测导出 | `scripts/swebench_adapter.py` 将 SWE-bench Lite / Verified 转为冻结 `EvaluationSuite` 并导出 `predictions.jsonl` |
| **FastAPI 生产模板 + Redis Streams** | 分层后端、Lua 原子脚本与消费者组 | Router → Repository（PostgreSQL 复合索引 + 乐观锁 CAS）→ Redis Streams (`XADD`/`XREADGROUP`/`XACK`/`XAUTOCLAIM`) + 死信队列 DLQ + Lua 滑动窗口限流与分布式锁 |
| **E2B Sandbox Runtime** | 沙箱预热池、单次隔离销毁与标签回收 | `repofix/sandbox_pool.py` 并发信号量 + 预热待机容器（用完即毁防止跨任务污染）+ `repofix.managed=true` 孤儿容器 Reaper GC |

---

## 三、总体系统架构

```mermaid
flowchart LR
    C[Client / CI / IDE] -->|POST /api/v1/tasks + Idempotency-Key| API[FastAPI Control Plane]
    C -->|GET /tasks/id/events + Last-Event-ID| API

    API -->|Lua ZSET 滑动窗口限流| R[(Redis 7)]
    API -->|Task / Event / 复合索引| PG[(PostgreSQL 16)]
    API -->|XADD repofix:tasks:stream| R
    API -->|/metrics| PROM[Prometheus]

    R -->|XREADGROUP / XAUTOCLAIM| W[Async Worker Pool]
    W -->|Lua 分布式锁 + CAS 抢占| PG
    W -->|Event 落库 + Pub/Sub 广播| R
    W -->|隔离副本 + AgentLoop| SB[Docker Sandbox Pool + Reaper GC]
    W -->|超最大重试次数| DLQ[(Redis DLQ)]
```

---

## 四、核心工程难点与面试高频追问（自查清单）

### 1. 为什么用 Redis Streams 而不是 Redis List 或纯 Pub/Sub 做任务队列？
- **Pub/Sub 不持久化、无 ACK**：Worker 重启或离线期间消息直接丢失；
- **List (`LPUSH`/`BRPOP`) 缺少消费者组和 Pending List**：Worker 取出任务后若进程 OOM 崩溃，任务会彻底丢失；
- **Redis Streams (`XREADGROUP` + `XACK` + `XAUTOCLAIM`)**：消息在未 `XACK` 前留在 PEL（Pending Entries List），其他健康 Worker 定期用 `XAUTOCLAIM` 接管超时僵尸任务，再配合 DB 乐观锁 CAS + 分布式锁保证**不丢不重**，超过 `max_retries` 路由至 `repofix:tasks:dlq` 便于排查。

### 2. 如何保证 SSE 断线重连时“既不丢事件，也不重复推送”？
- `task_events` 表以 `(task_id, seq)` 为唯一约束，每个任务的事件分配严格单调递增的 `seq`；
- 客户端重连时通过 HTTP 标准头 `Last-Event-ID`（或 `?after_seq=`）传入上次收到的最大序号；
- 服务端采用 **“先订阅 Pub/Sub、再查数据库历史增量、最后按 `seq <= last_sent` 去重”** 的顺序：即使 DB 查询期间 Worker 又写入了新事件，也会被先挂载的 Pub/Sub 缓冲捕获，并通过 `seq` 过滤掉重叠项，确保严格保序、零丢失、零重复。

### 3. 如何防止客户端超时重试或重复点击导致重复烧 LLM Token？
- API 支持 `Idempotency-Key` 请求头；
- 数据库层建立 `(tenant_id, idempotency_key)` 联合唯一索引（`uq_repair_tasks_tenant_idem`）；
- 高并发同时到达时即使读检查同时未命中，也会由数据库唯一约束捕获 `IntegrityError` 并回查返回已有任务（返回 `200 OK` 与 `deduplicated: true`），只入队一次，杜绝重复消耗 Token。

### 4. 为什么分布式锁释放和滑动窗口限流要用 Lua 脚本？
- **分布式锁**：如果先 `GET` 再 `DEL`，两条命令之间锁可能过期并被别的 Worker 抢走，导致误删他人锁；用 Lua 脚本在 Redis 单线程中原子校验 token 后再 `DEL` / `PEXPIRE`；
- **滑动窗口限流**：`ZREMRANGEBYSCORE` → `ZCARD` → `ZADD` → `PEXPIRE` 合并进单段 Lua，避免并发请求穿透限流阈值，且相比固定窗口消除临界突刺。

### 5. 为什么 Docker 预热池里的容器“用完即毁”而不是反复复用？
- 预热待机容器（Warm Standby）提前完成了 Linux namespaces/cgroups 创建与镜像层挂载，降低冷启动尾延迟；
- 但被测仓库可能包含不受信任代码或残留进程/临时文件，**单次执行结束后立即 `docker rm -f` 销毁并在后台异步补充新待机容器**，同时给所有容器打上 `repofix.managed=true` 和 `repofix.created_at` 标签，配合后台 Reaper GC 定期清理超时/崩溃遗留的孤儿容器，在速度与强隔离之间取得平衡；
- **真实踩坑记录（`--read-only` 下的工作区注入与尾延迟优化）**：
  1. Docker Daemon 在启用 `--read-only` 根文件系统时会直接拒绝 `docker cp`（即使目标 `/workspace` 是可写 `tmpfs` 挂载点）。本项目保留 `--read-only` 强隔离不妥协，改用 `docker exec -i` 通过标准输入管道流式传入 tar 归档并在容器内解压至 `--tmpfs /workspace:rw,noexec,nosuid,mode=1777`；
  2. 初始拆成“两次 `docker exec` + 同步 `docker rm -f`”时，预热耗时反而不如冷启动（225ms vs 219ms）；随后将“tar 解压 + `pytest.main()`”融合为**单次 `docker exec -i` RPC** 并把销毁移至后台异步线程池，真实 5 轮实测均值从 **245.7 ms 降至 136.9 ms（-44.3%）**，尾延迟毛刺从 **429 ms 降至 142 ms（-66.8%）**。

### 6. 多进程部署 `api` 与 `worker` 同时写 `task_events`，怎么保证同一任务的 `seq` 不冲突？
- 进程内 `threading.RLock` 无法跨 OS 进程互斥；
- 在 PostgreSQL 事务内，写入 `task_events` 前先对父表 `repair_tasks` 对应任务行执行 **`SELECT id FROM repair_tasks WHERE id = :task_id FOR UPDATE`** 获取行级排他锁，再读 `MAX(seq)` 并插入 `seq + 1`，最后外层配 `IntegrityError` 重试兜底。这样既避免全表锁（不同任务完全并发写入），又保证同一任务在多进程下的严格单调序号。

### 7. 大模型服务除了接口 QPS 限流，怎么做租户级 Token 配额管控？幂等重试碰到剩余配额不足怎么避免误杀？
- **两阶段 Lua 原子配额治理**：
  1. **入队前预扣（`LUA_TOKEN_QUOTA_RESERVE`）**：按任务 `max_tokens`（或默认预估值）原子校验并预扣租户窗口配额，超限直接返回 `429`；
  2. **幂等键前置短路**：先查 `(tenant_id, idempotency_key)` 联合唯一索引，若命中已有任务直接返回 `200 OK`，**跳过预扣阶段**，避免合法重试被剩余配额误杀；并发竞态落败方捕获后立刻回滚预扣；
  3. **完结多退少补（`LUA_TOKEN_QUOTA_RECONCILE`）**：Worker 执行完毕拿到真实 `total_tokens` 后按 `delta = actual - reserved` 原子平账，取消队列中任务时全额退还。

### 8. 用 Redis Streams 做异步队列，为什么不能用 `XLEN` 监控真实队列积压量？
- `XACK` 只把消息从消费者组的 PEL（Pending Entries List）移除，**不会删除 Stream 中的历史条目**，因此 `XLEN` 会一直增长而高估积压；
- 本项目使用 **`XINFO GROUPS` 中的 `pending + lag`**（已投递未确认 + 尚未投递）精确统计真实队列深度，并在 `XADD` 时设置 `MAXLEN ~ 10000` 近似裁剪，防止 Redis 内存无限膨胀。

### 9. 接入思考模型（如 DeepSeek-V4.1-Flash）跑 Coding Agent 时，遇到过什么真实生产故障？如何量化修复？
- 在 20 题真实 SWE-bench Lite 试跑中，遥测发现思考模型在复杂补丁步会耗尽 `max_tokens` 输出空 `content` 和空 `tool_calls`，旧版 `format_retry` 保留 `thinking=auto` 重试导致单步输出飙至 `14.8k`–`35.5k` tokens（单题成本暴涨 5 倍并触发 `token_budget_reserve`）。
- 在 `repofix/provider.py` 中增加 **Thinking-Exhaustion Fallback**：检测到空动作响应时自动将当次重试降级为 `extra_body={"thinking": {"type": "disabled"}}` 并记录 `thinking_fallback:disabled` 诊断事件，同时收紧输出上限为 `3072/4096`。全量 40 轮中成功挽救 **26 次**思考耗尽，单轮实扣成本直降 **`-36.3%`**（`¥0.179 → ¥0.114`）。

### 10. 真实 SWE-bench Lite 20 题消融中，开启 `seed_failure_context + verify_after_patch + rollback_on_failure` 带来了哪些正收益与代价权衡？
- **正收益**：在 11 道配对双解题上，平均 LLM 请求数下降 **`-18.8%`**（`9.18 → 7.45`，`sympy-24066` 从 `12 → 5` 降 `-58.3%`）、成功解题耗时下降 **`-25.3%`**（`37.1s → 27.7s`），且 **8/8 修改失败任务实现 100% 事务级干净回滚（0 脏仓库，对比基线残留 6 个脏仓库）**。
- **代价权衡**：在严格 `80k` 硬预算下，首步 4 源大块注入叠加失败测试长回溯将 Prompt Cache 命中率从 `33.4%` 拉低至 `28.2%`，并使 2 道多轮难题（`pylint-7993`、`sympy-21612`）在 `75k–79.9k` tokens 撞顶（总 Pass@1 `55.0%` vs 核心基线 `65.0%` / 目标文件定位 `95.0%`）。结论：`verify_after_patch + rollback_on_failure` 应常开，而失败回溯注入需改为尾部断言摘要裁剪 + 前缀隔离以保护 KV Cache 命中率。
