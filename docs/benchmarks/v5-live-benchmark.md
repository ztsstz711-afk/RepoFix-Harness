# RepoFix Control Plane & Sandbox Pool 实测性能记录（v5.0）

> 所有数据均在真实 **PostgreSQL 16 + Redis 7 + Docker Engine 29.8.2（OrbStack / Apple Silicon 16GB RAM）** 环境下实测采集，附完整复现命令；本报告衡量的是控制面吞吐、幂等/限流/配额正确性、SSE 补发延迟与 Docker 沙箱调度开销（不混同于大模型在外部仓库上的修复成功率）。

---

## 一、Docker 受限沙箱池冷热对比实测

- **安全基线**：冷启动与预热容器均强制开启 `--network none`、`--read-only`、`--cap-drop ALL`、`--security-opt no-new-privileges`、`--memory 512m`、`--cpus 1.0`、`--pids-limit 256`、`--user uid:gid`。
- **优化内容**：
  1. 解决 Docker Daemon 在 `--read-only` 根文件系统下拒绝 `docker cp` 的问题，改用 `docker exec -i` 管道流式传入 tar 到 `--tmpfs /workspace:rw,noexec,nosuid,mode=1777`；
  2. 将“工作区注入”与 `pytest.main()` 融合为**单次 `docker exec -i` RPC**（省去 1 次容器 exec 与 1 次 Python 解释器启动）；
  3. 将单次即毁容器的 `docker rm -f` 移出请求关键路径，由后台线程池异步清理（`shutdown()` 负责排空确保零泄漏）。

| 模式（5 轮实测） | 单次耗时样本 (ms) | 均值 (ms) | 最大尾延迟 (ms) | 相对冷启动变化 |
| --- | --- | ---: | ---: | ---: |
| Cold `docker run --rm` | `429.0 / 213.3 / 191.8 / 184.8 / 209.5` | **245.7** | 429.0 | 基线 |
| Warm Pool（融合单次执行 + 异步销毁） | `132.6 / 142.4 / 138.3 / 136.2 / 134.9` | **136.9** | **142.4** | **均值 -44.3% / 尾延迟 -66.8%** |

- 孤儿容器回收（Reaper GC）：实测自动识别 `repofix.managed=true` 过期容器并强杀回收，宿主机零残留。

---

## 二、真实 PostgreSQL 16 + Redis 7 控制面并发压测

复现命令：

```bash
docker compose up -d --wait postgres redis
python scripts/load_test.py \
  --database-url "postgresql+psycopg://repofix:repofix_dev_password@127.0.0.1:5432/repofix" \
  --redis-url "redis://127.0.0.1:6379/0" \
  --requests 80 --concurrency 16 --worker-concurrency 4
```

| 指标 | 实测结果 | 说明 |
| --- | ---: | --- |
| 总请求 / 并发度 | `80 req / 16 并发` | 开启真实 Lua 滑动窗口限流 + Lua Token 配额预扣 + PG 持久化 + Redis Streams 入队 |
| 提交接口吞吐（QPS） | **`162.62 req/s`** | 单节点 Uvicorn + 真实网络 PostgreSQL 16 + Redis 7 |
| 并发幂等防重 | **`60 × 202 + 20 × 200`** | 20 次并发重复 `Idempotency-Key` 100% 精准去重，未重复入队、未重复扣配额 |
| 提交延迟 P50 / P95 / P99 | **`98.42 / 147.51 / 151.25 ms`** | 含 DB 事务与 Redis Lua 往返 |
| SSE `Last-Event-ID` 重连补发 P50 / P95 | **`3.10 / 3.99 ms`** | 从 PG 增量查询 + Pub/Sub 衔接 |
| 异步 Worker 端到端完成率 | **`100%`（0 DLQ / 0 积压）** | 全部隔离工作区通过独立 `pytest` 验收 |

---

## 三、全量自动化回归与 5 容器生产栈验收

1. **自动化回归**：`pytest -q` → **`289 passed, 11 skipped`**（0 failed；含 4 项真实 Docker 受限容器集成测试、沙箱池并发/GC 测试、Lua 协调原语测试、FastAPI+Worker+SSE+配额端到端测试、跨线程事件单调序号测试、SWE-bench 适配测试）。
2. **真机集成脚本**：`python scripts/verify_live_stack.py` → 真实 Redis 7（4 项 Lua & Streams 原语）+ 真实 PostgreSQL 16 + 真实 Docker 修复闭环 + 沙箱池冷热与 GC **全部通过**。
3. **5 容器编排验收**：`docker compose up -d --build --wait` 拉起 `postgres:16-alpine`、`redis:7-alpine`、`repofix-api`、`repofix-worker`、`prom/prometheus:v2.54.1` 全部 `Healthy`，Dashboard（`http://127.0.0.1:8000/`）返回 200，Prometheus（`http://127.0.0.1:9090`）成功持续抓取 `repofix-api:8000/metrics`（target 状态 `up`）。
