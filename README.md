# RepoFix-Harness（v5.1）

[![CI](https://github.com/ztsstz711-afk/RepoFix-Harness/actions/workflows/ci.yml/badge.svg)](https://github.com/ztsstz711-afk/RepoFix-Harness/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB)
![FastAPI](https://img.shields.io/badge/FastAPI-Async%20Control%20Plane-009688)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1)
![Redis](https://img.shields.io/badge/Redis-7%20Streams%20%2B%20Lua-DC382D)
![Docker](https://img.shields.io/badge/Docker-ReadOnly%20Sandbox%20Pool-2496ED)
![License](https://img.shields.io/badge/License-MIT-green.svg)

面向 Python 仓库 Bug 自动修复的 **高可用 Coding Agent 后端平台与受限沙箱执行引擎**。模型负责理解任务、调用受限工具并生成补丁；平台负责多租户异步调度、幂等防重与 Token 配额治理、禁网只读 Docker 沙箱预热池隔离测试、冲突安全回滚，以及基于独立 `pytest` 的真实闭环验收。

> 详细系统设计见 [后端控制面架构说明](docs/backend-architecture.md) ｜ 实测报告见 [SWE-bench Lite 20 题跨仓库消融报告](docs/benchmarks/swebench-lite-ablation.md) 与 [v5.0 真实 PG16+Redis7+Docker 压测报告](docs/benchmarks/v5-live-benchmark.md)。

---

## 核心实测指标

| 评测维度 | 核心配置与场景 | 实测结果 |
| :--- | :--- | :--- |
| **SWE-bench Lite 20 题真题** | 4 仓库（`sympy` / `pylint` / `seaborn` / `flask`），40 轮配对，离线只读 Docker 沙箱（`--network none --read-only --cap-drop ALL`），DeepSeek | **`65.0%`（13/20）Pass@1**，**`95.0%`（19/20）**根因文件定位，单道已解 Bug 仅 **`$0.0257`（约 ¥0.18）** |
| **思考模型故障降级** | `Thinking-Exhaustion Fallback`（空响应重试自动降级 `thinking=disabled`） | 挽救 **26 次** 思考耗尽死循环，单轮实扣成本直降 **`-36.3%`**（`¥0.179 → ¥0.114`） |
| **增强消融与安全回滚** | 11 道配对双解题开启上下文注入 + 补丁自检 + 失败回滚 | 模型请求数 **`-18.8%`**（单题最高 `-58.3%`），耗时 **`-25.3%`**，**`100%`（8/8）**失败干净回滚 |
| **后端控制面压测** | 真实 PostgreSQL 16 + Redis 7 + FastAPI，16 并发 | 吞吐 **`162.6 QPS`**，20 并发幂等防重 **`20/20`** 零漏重，SSE `Last-Event-ID` 补发 P95 **`3.99 ms`** |
| **Docker 沙箱预热池** | 单次融合 `docker exec -i` 管道流式注入 tmpfs + 异步销毁 | 均值执行耗时从 `245.7 ms` 降至 **`136.9 ms`（`-44.3%`）**，尾延迟降 **`-66.8%`** |
| **自动化测试回归** | 全仓单元 + 集成 + 真实 Docker 边界隔离测试 | **`290 passed, 0 failed`** |

---

## 总体系统架构（Control Plane + Worker + Sandbox Pool）

```mermaid
flowchart LR
    C[Client / CI / IDE] -->|POST /api/v1/tasks + Idempotency-Key| API[FastAPI Control Plane]
    C -->|GET /tasks/id/events + Last-Event-ID| API

    API -->|Lua ZSET 滑动窗口限流 + 两阶段配额| R[(Redis 7)]
    API -->|Task / Event / FOR UPDATE 行锁| PG[(PostgreSQL 16)]
    API -->|XADD repofix:tasks:stream| R
    API -->|/metrics| PROM[Prometheus]

    R -->|XREADGROUP / XAUTOCLAIM| W[Async Worker Pool]
    W -->|Lua 分布式锁 + CAS 抢占| PG
    W -->|Event 落库 + Pub/Sub 广播| R
    W -->|隔离副本 + AgentLoop| SB[Read-Only Docker Sandbox Pool + Reaper GC]
    W -->|超最大重试次数| DLQ[(Redis DLQ)]
```

### 核心工程模块

- **FastAPI 异步控制面与实时看板（`repofix/server/app.py`, `static/index.html`）**：支持 `Idempotency-Key` 幂等前置短路（防重试重复扣费）、租户级滑动窗口限流、**Lua 两阶段 Token 配额治理（预扣 + 完结按实平账）**、合作式取消、冲突安全回滚、原生 SSE 监控看板（`GET /`）与 Prometheus `/metrics`。
- **事件溯源与无损 SSE 推流（`GET /api/v1/tasks/{id}/events`）**：通过 PostgreSQL 父任务行 `SELECT ... FOR UPDATE` 排他锁保证多进程单调递增 `seq` 落库；客户端断线携带 `Last-Event-ID` 重连时先订阅 Pub/Sub 再查 DB 历史增量并按 `seq` 去重，保证零丢失、零重复。
- **PostgreSQL + Redis Streams 异步解耦（`repofix/server/db.py`, `coordination.py`, `worker.py`）**：复合索引与乐观锁 CAS 状态抢占；Redis Streams 消费者组（`XADD MAXLEN ~` / `XREADGROUP` / `XACK` / `XAUTOCLAIM` 接管崩溃任务 + 死信队列 DLQ + `XINFO GROUPS` 真实积压监控）；同时内置 SQLite + 内存协调适配器便于零依赖本地测试与 CI。
- **受限 Docker 沙箱预热池与孤儿回收（`repofix/sandbox_pool.py`）**：并发信号量限流、预热待机容器用完即毁防跨任务污染；针对 `--read-only` 根文件系统禁用 `docker cp`，改为单次融合 `docker exec -i` 管道流式 tar 注入 tmpfs 执行并后台异步销毁，叠加基于 `repofix.managed=true` 标签的超时/孤儿容器 Reaper GC。
- **有界单任务 Agent Harness（`repofix/`）**：受限工具接口（`list/search/read/apply_patch/run_command`）、请求/Token/步数硬预算、重复动作检测、原子 trace/journal/checkpoint 与独立 baseline/final `pytest` 验收。

---

## 快速开始

### 1. 一键启动后端控制面（Docker Compose / 本地模式）

```bash
# 生产形态：PostgreSQL 16 + Redis 7 + FastAPI 控制面 + 独立 Worker + Prometheus
# 启动后访问 Dashboard: http://127.0.0.1:8000/  |  Prometheus: http://127.0.0.1:9090/
docker compose up -d --build --wait

# 本地免外部依赖快速启动（SQLite + 内存队列 + 内嵌异步 Worker）
pip install -e ".[server,dev]"
repofix-api --host 127.0.0.1 --port 8000 --embedded-worker

# 运行自动化回归、全链路验收与 16 并发压测
pytest
python scripts/verify_live_stack.py
python scripts/load_test.py --requests 80 --concurrency 16 --worker-concurrency 4
```

### 2. 单任务 CLI 与 SWE-bench 评测

```bash
# 环境自检（检查 Git、pytest 与 Docker 沙箱前置条件）
repofix-doctor

# 对指定 Python 仓库执行有界修复
repofix --repo <python-repo> \
  --task "Fix the failing tests" \
  --execution-backend docker \
  --max-requests 8 \
  --max-tokens 20000
```

<details>
<summary>Windows PowerShell 快速脚本与命令行入口一览</summary>

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup_project.ps1 -BuildSandbox
.\.venv\Scripts\Activate.ps1
.\scripts\setup_deepseek.ps1
.\scripts\run_demo.ps1
```

| Command | Purpose |
| :--- | :--- |
| `repofix-api` | 启动 FastAPI 控制面（异步任务提交、幂等防重、限流、SSE 实时流、`/metrics`） |
| `repofix-worker` | 启动独立异步 Worker（消费 Redis Streams、并发执行、重试/DLQ、孤儿容器回收） |
| `repofix` | 运行单个有界修复任务 |
| `repofix-doctor` | 不调用模型，检查 Git、pytest 与 Docker 前置条件 |
| `repofix-eval` | 在隔离副本中执行冻结评测清单 |
| `repofix-compare` | 在身份一致后比较两份评测报告 |
| `repofix-runs` | 查看、续跑或安全回滚历史运行 |

</details>

---

## 仓库结构

```text
repofix/
  server/            FastAPI 控制面、PG 仓储、Redis Streams/Lua 协调层、异步 Worker、SSE 看板
  sandbox_pool.py    禁网只读 Docker 沙箱预热池、流式 tar 注入与 Reaper GC
  agent / provider   有界 Agent Loop、Thinking-Exhaustion Fallback、工具策略与回滚
scripts/             SWE-bench 适配器、真实栈验收（verify_live_stack.py）与压测（load_test.py）
sandbox/             受限 pytest Docker 镜像定义
deploy/              Prometheus 监控配置
docs/                后端控制面架构说明与 SWE-bench / 压测实测报告
tests/               290 项单元、集成与受限 Docker 沙箱边界测试
evals/               冻结的评测 manifest
docker-compose.yml   PG16 + Redis7 + API + Worker + Prometheus 一键编排
```

## 评测原则与安全边界

- **严苛可复核评测**：公开评测仅采用冻结任务清单、独立 baseline/final `pytest` 与改动范围校验；失败任务不替换、不选择性重跑，不将“模型自称修好了”计为成功。
- **安全边界**：Docker 仅隔离目标仓库中的测试执行；对不可信仓库请在独立 worktree/临时副本中运行，并在提交前人工审查最终 diff。
