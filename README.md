# RepoFix-Harness

[![CI](https://github.com/ztsstz711-afk/RepoFix-Harness/actions/workflows/ci.yml/badge.svg)](https://github.com/ztsstz711-afk/RepoFix-Harness/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB)
![License](https://img.shields.io/badge/License-MIT-green.svg)

面向 Python 仓库 Bug Repair 的 Coding Agent Harness。模型负责理解任务、选择工具和生成补丁；Harness 负责限制动作、保存状态、隔离测试、校验修改范围，并以独立 pytest 决定是否真的修复成功。

```text
Repo + repair task
  -> preflight
  -> independent baseline pytest
  -> context + bounded model action
  -> safe tool runtime
  -> checkpoint / trace
  -> independent final pytest + changed-file check
  -> verified success or preserved failure
```

## 核心设计

```mermaid
flowchart LR
    U[Repo + Task] --> P[Preflight]
    P --> B[Baseline pytest]
    B --> C[Context Builder]
    C --> L[LLM Provider]
    L --> G{Schema / Policy / Budget}
    G --> T[Tool Runtime]
    T --> S[Checkpoint + Trace]
    T --> V[Independent final pytest]
    V --> R[result.json]
```

- **真实 Agent 闭环**：模型选择 `list/search/read/apply_patch/run_command` 等受限动作，而非固定脚本式修复。
- **独立验收**：模型的 `finish` 不代表成功；Harness 重跑 final pytest，并检查实际改动文件范围。
- **有界执行**：请求数、token、步骤数、输出长度、可改文件数与可执行命令均有限制。
- **可恢复状态**：原子 trace、工作区 journal、checkpoint 与冲突安全回滚使中断可审计。
- **受限测试环境**：Docker pytest 可禁网、只读挂载、只读根文件系统并限制资源。

## 当前验证状态

- **全仓自动化回归（含真实 Docker 容器边界测试）**：`290 passed, 11 skipped, 0 failed`（含 4 项受限 Docker 沙箱边界/超时/隔离测试、Thinking-Exhaustion Fallback 单测、FastAPI+PG/Redis 端到端与协调层测试）。
- **真实 SWE-bench Lite 20 题跨仓库消融（DeepSeek-V4.1-Flash / `deepseek-flash`）**：在 4 个主流开源仓库（`sympy` 11 / `pylint` 4 / `seaborn` 3 / `flask` 2）离线只读 Docker 沙箱（`--network none --read-only --cap-drop ALL`）上完成 40 轮全量配对实测（零挑题、完整 SHA-256 指纹与官方 `predictions.jsonl` 导出，详报见 [SWE-bench Lite 消融报告](docs/benchmarks/swebench-lite-ablation.md)）：
  - **核心 Harness v5.1（`baseline_naive`）**：实现 **`13/20 (65.0%)` 真实 Pass@1** 与 **`19/20 (95.0%)` 目标文件定位命中率**，单题均价 **`$0.0167`**（单道已解 Bug 仅 **`$0.0257` ≈ ¥0.18**），Prompt Cache 命中率 **`33.4%`**；
  - **Thinking-Exhaustion Fallback 优化实证**：捕获并修复思考模型耗尽 `max_tokens` 空响应重试死循环（`provider.py` 自动降级 `thinking=disabled`），全量挽救 **26 次** 思考耗尽，单轮实扣成本直降 **`-36.3%`**（`¥0.179 → ¥0.114`）；
  - **全量增强消融（`harness_v5`: `+ seed_failure_context + verify_after_patch + rollback_on_failure`）**：在 11 道配对双解题上将平均 LLM 请求数降低 **`-18.8%`**（`9.18 → 7.45`，单题最高 **`-58.3%`**）、成功解题耗时降低 **`-25.3%`**（`37.1s → 27.7s`），且 **8/8 修改失败任务全部干净回滚（0 脏仓库）**；同时定量揭示了首步大块注入叠加长回溯在 `80k` 硬预算下使 2 道多轮难题撞顶的工程权衡。
- **真实 PG16 + Redis7 + Docker 后端压测**：详见 [v5.0 后端压测报告](docs/benchmarks/v5-live-benchmark.md)（16 并发 **`162.6 QPS`**、并发幂等 20/20、SSE `Last-Event-ID` 重连补发 P95 **`3.99 ms`**、Docker 预热池执行均值降 **`-44.3%`**）。

## 快速开始

```powershell
git clone https://github.com/ztsstz711-afk/RepoFix-Harness.git
cd RepoFix-Harness
powershell -ExecutionPolicy Bypass -File .\scripts\setup_project.ps1 -BuildSandbox
.\.venv\Scripts\Activate.ps1
```

配置 OpenAI-compatible provider 后运行隔离演示：

```powershell
.\scripts\setup_deepseek.ps1
.\scripts\run_demo.ps1
```

或对指定 Python 仓库运行：

```powershell
repofix --repo <python-repo> `
  --task "Fix the failing tests" `
  --execution-backend docker `
  --max-requests 8 `
  --max-tokens 20000
```

## 命令行入口

| Command | Purpose |
| --- | --- |
| `repofix` | 运行一个有界修复任务 |
| `repofix-doctor` | 不调用模型，检查 Git、pytest 与 Docker 前置条件 |
| `repofix-eval` | 在隔离副本中执行冻结评测清单 |
| `repofix-compare` | 在身份一致后比较两份评测报告 |
| `repofix-runs` | 查看、续跑或安全回滚历史运行 |
| `repofix-api` | 启动 FastAPI 控制面（异步任务提交、幂等防重、限流、SSE 实时流、`/metrics`） |
| `repofix-worker` | 启动独立异步 Worker（消费 Redis Streams、并发执行、重试/DLQ、孤儿容器回收） |

## v5.0 后端控制面与 Agent 沙箱调度（Control Plane + Sandbox Pool）

在保留严谨单任务 Harness 的基础上，v5.0 补齐了面向多租户并发场景的后端工程与 Agent Infra 底座（详细设计与面试深挖见 [后端控制面架构说明](docs/backend-architecture.md)，真实 PostgreSQL 16 + Redis 7 + Docker 实测数据见 [v5.0 压测报告](docs/benchmarks/v5-live-benchmark.md)）：

- **FastAPI 异步控制面与实时看板 (`repofix/server/app.py`, `static/index.html`)**：支持 `Idempotency-Key` 幂等提交（前置短路防重复扣配额）、租户级滑动窗口限流与 **Lua 两阶段 Token 配额治理（预扣 + 多退少补）**、合作式取消、冲突安全工作区回滚、原生 SSE 实时运维看板（`GET /`）与 Prometheus `/metrics`。
- **事件溯源与无损 SSE 流 (`GET /api/v1/tasks/{id}/events`)**：PostgreSQL 行级排他锁（`SELECT ... FOR UPDATE`）保障多进程单调递增 `seq` 写入 `task_events`，支持 `Last-Event-ID` 断线增量补发，先订阅 Pub/Sub 再查库并按 `seq` 去重，保证零丢失零重复。
- **PostgreSQL + Redis Streams 异步解耦 (`repofix/server/db.py`, `coordination.py`, `worker.py`)**：复合索引与乐观锁 CAS 状态抢占；Redis Streams 消费者组（`XADD MAXLEN ~` / `XREADGROUP` / `XACK` / `XAUTOCLAIM` + 死信队列 DLQ + `XINFO GROUPS` 真实积压监控）与 Lua 原子脚本；同时提供零外部依赖的 SQLite + 内存协调适配器用于本地与 CI 回归。
- **Docker 沙箱并发池与孤儿回收 (`repofix/sandbox_pool.py`)**：有界并发信号量、预热待机容器（融合单次 `docker exec -i` 流式注入执行 + 后台异步单次销毁，实测平均执行延迟较冷启动降低 **44.3%**，并保留 `--read-only` 强隔离）以及基于标签的超时/孤儿容器 Reaper GC。
- **SWE-bench 适配与压测脚本**：`scripts/swebench_adapter.py` 支持仓库检出（`prepare-repos`）、冻结清单生成（`build-manifest`）及标准 `predictions.jsonl` 导出；`scripts/verify_live_stack.py` 与 `scripts/load_test.py` 可一键复现真实 PG/Redis/Docker 联调与压测。

### 一键启动后端控制面（Docker Compose / 本地开发）

```bash
# 生产形态：PostgreSQL 16 + Redis 7 + FastAPI API + 独立 Worker + Prometheus
# 启动后访问 Dashboard: http://127.0.0.1:8000/  |  Prometheus: http://127.0.0.1:9090/
docker compose up -d --build --wait

# 本地免外部依赖快速启动（SQLite + 内存队列 + 内嵌异步 Worker）
pip install -e ".[server,dev]"
repofix-api --host 127.0.0.1 --port 8000 --embedded-worker

# 运行真实 PG + Redis + Docker 全链路验收与并发压测
python scripts/verify_live_stack.py
python scripts/load_test.py --requests 80 --concurrency 16 --worker-concurrency 4
```

## 评测原则

公开评测只使用冻结任务、独立 baseline/final pytest、明确的改动范围 oracle 和完整 report/manifest 对应关系。失败任务不替换、不选择性重跑，也不在结果出现后增加预算。

历史过程与原始模型轨迹不作为 GitHub 展示内容。最终公开结果只会在 manifest、原始 report、运行环境与源码版本可以一一对应时出现；因此仓库不把“模型说修好了”当作项目指标。

## 仓库结构

```text
repofix/   Agent loop、provider、context、tool policy、workspace 与 evaluation
tests/     不调用真实 API 的单元与集成测试
evals/     冻结的评测 manifest
sandbox/   受限 pytest Docker image
scripts/   环境、provider 与评测准备脚本
docs/      架构和最终展示说明
```

## 安全边界

Docker 只隔离目标仓库中的 pytest 执行；Harness 本身与 Agent 写入仍在宿主机。因此对不可信仓库，应在独立 worktree 或临时副本中运行，先执行 `repofix-doctor`，并在提交前人工审查最终 diff。

## 非目标

- 不用多 Agent、MCP、长期记忆或 UI 堆叠代替可验证的修复闭环；
- 不允许任意 shell；
- 不把小型自定义评测写成 SWE-bench 或任意仓库上的成功率；
- 不上传原始模型轨迹、外部 benchmark 工作区、密钥或过程性版本记录。
