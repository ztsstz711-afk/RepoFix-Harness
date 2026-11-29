# RepoFix-Harness v5.1 — 真实 SWE-bench Lite 20 题跨仓库消融评测报告

> 所有数据均来自本机 OrbStack 离线 Docker 沙箱（`--network none --read-only --cap-drop ALL --security-opt no-new-privileges --memory 512m`）+ 真实 DeepSeek API（`deepseek-flash` / DeepSeek-V4.1-Flash）全量运行，零手工挑题、零 Mock 替代。

---

## 1. 实验元数据与可复现指纹

| 字段 | 实测值 |
| --- | --- |
| 评测集来源 | `princeton-nlp/SWE-bench_Lite`（`test` split，纯 Python pytest 仓库按最新日期确定性抽样 + 离线沙箱 Base 必败 / Gold Patch 必过双验） |
| 覆盖仓库（20 题） | `sympy/sympy` (11)、`pylint-dev/pylint` (4)、`mwaskom/seaborn` (3)、`pallets/flask` (2) |
| 冻结 Manifest | `evals/swebench-lite-20-ablation.json`（40 次配对运行） |
| Manifest SHA-256 | `ea730d82984606df22b2b41e4908ecd05c675ab41787fce06e1d2ef318a25bd2` |
| Harness Source SHA-256 | `4d9024a8c1f184770b19298dfed647623a7dd85d73bac5314dd24ddb4d6d65b2` |
| 真实模型 | `deepseek-flash`（`temperature=0`、`native_tool_calls=true`、`thinking_mode=auto` + Thinking-Exhaustion Fallback） |
| 沙箱镜像 | `repofix-swebench:py310`（`sandbox/Dockerfile.swebench`，Python 3.10 + 离线预装依赖） |
| 单题硬预算上限 | `max_steps=14`、`max_requests=12`、`max_tokens=80,000`、`max_output_tokens=3072`、`patch_max_output_tokens=4096` |
| 计价口径（官方峰值） | Input miss `\$0.30/1M`、Prompt Cache hit `\$0.006/1M`、Output `\$1.20/1M` |
| 全量 40 轮总耗时 / 扣费 | 约 29.5 分钟；总消耗 `2,107,230` tokens，理论 USD `\$0.7313`，账户实扣 `¥4.55 CNY`（单轮 `¥0.114`） |
| 官方格式预测导出 | `eval-results/swebench-lite-20-v5.1/predictions_baseline.jsonl` & `predictions_harness_v5.jsonl` |

---

## 2. 核心消融总表（Controlled Ablation）

两个对照变体运行在完全相同的底层 Harness 运行时（阶段动作策略 + 工作集裁剪 + `old_text/new_text` 局部补丁 + Thinking-Exhaustion Fallback + 离线只读 Docker 沙箱 + 同等 `12 req / 80k tok` 预算），严格隔离 3 项增强开关：
- **`baseline_naive`（Core Harness v5.1）**：`seed_failure_context=false`、`verify_after_patch=false`、`rollback_on_failure=false`
- **`harness_v5`（Full Context + Auto-Verify + Rollback）**：`seed_failure_context=true`、`verify_after_patch=true`、`rollback_on_failure=true`

| 指标 | `baseline_naive` (Core v5.1) | `harness_v5` (Full v5.1) | 对比结论 |
| --- | ---: | ---: | --- |
| **整体 Pass@1（独立 `final_test_command` 验收）** | **13 / 20 (65.0%)** | 11 / 20 (55.0%) | 核心运行时即达 65% Pass@1；见第 5 节根因分析 |
| **目标文件定位命中率（Gold Patch Scope Oracle）** | **19 / 20 (95.0%)** | 17 / 20 (85.0%) | 跨 4 大仓库代码定位精准度极高 |
| **全量平均 LLM 请求数 / 步数** | 10.30 req / 8.75 steps | **9.40 req (-8.7%) / 8.20 steps (-6.3%)** | 自动补丁后验证省去显式 `run_command` 轮次 |
| **配对双解题（11 题）平均请求数** | 9.18 req | **7.45 req (-18.8%)** | 单题最高降幅达 **-58.3%**（`sympy-24066`: `12 → 5`） |
| **配对双解题（11 题）平均步数** | 8.27 steps | **7.09 steps (-14.3%)** | 显著缩短交互链路 |
| **配对双解题（11 题）平均 Token / 成本** | 41,255 tok / `\$0.0125` | **38,320 tok (-7.1%) / `\$0.0122` (-2.3%)** | 单题最高省 token **-52.4%**（`sympy-24066`） |
| **成功解题平均端到端耗时** | 37.1 s | **27.7 s (-25.3%)** | 显著降低成功任务端到端延迟 |
| **Prompt Cache 命中率** | **33.4%** (`295.8k / 886.2k`) | 28.2% (`262.3k / 928.5k`) | 首步大量动态注入会轻微扰动前缀缓存复用 |
| **格式重试次数（20 题合计）** | 32 | **28 (-12.5%)** | 更少工具格式错误 |
| **Thinking-Exhaustion Fallback 触发挽救次数** | 10 次 | 16 次 | 共挽救 26 次思考耗尽空响应死循环 |
| **失败任务干净回滚（`failed_left_dirty`）** | 0 / 7 回滚（**6 个仓库残留脏补丁**） | **8 / 8 修改失败全部干净回滚（0 脏仓库）** | **100% 事务级工作区回滚保障** |
| **单题平均成本 / 单道已解 Bug 成本** | **`\$0.0167` / `\$0.0257`（约 ¥0.18/Bug）** | `\$0.0199` / `\$0.0361` | 极高性价比离线修复闭环 |

### 分仓库通过率明细

| 仓库 | 题数 | `baseline_naive` (Core v5.1) | `harness_v5` (Full v5.1) |
| --- | ---: | ---: | ---: |
| `sympy/sympy` | 11 | **8 / 11 (72.7%)** | 7 / 11 (63.6%) |
| `mwaskom/seaborn` | 3 | **2 / 3 (66.7%)** | **2 / 3 (66.7%)** |
| `pallets/flask` | 2 | **1 / 2 (50.0%)** | **1 / 2 (50.0%)** |
| `pylint-dev/pylint` | 4 | **2 / 4 (50.0%)** | 1 / 4 (25.0%) |
| **合计** | **20** | **13 / 20 (65.0%)** | **11 / 20 (55.0%)** |

---

## 3. 20 题全量配对逐题明细

| SWE-bench Instance ID | Core v5.1 状态 | Req / Tokens | Full v5.1 状态 | Req / Tokens | 失败回滚 | 配对效率对比（已解题） |
| --- | --- | ---: | --- | ---: | :---: | --- |
| `pallets__flask-5063` | `verification_failed` | 12 / 62,414 | `budget_exhausted` | 12 / 79,632 | ✅ 已回滚 | — |
| `pallets__flask-4045` | **success** | 10 / 33,351 | **success** | **6 / 21,663** | — | **Req -40.0%，Tok -35.0%** |
| `pylint-dev__pylint-7993` | **success** | 11 / 63,527 | `budget_exhausted` | 12 / 79,903 | ✅ 已回滚 | 见第 5 节（撞 80k 上限） |
| `pylint-dev__pylint-7228` | `budget_exhausted` | 12 / 65,541 | `budget_exhausted` | 12 / 66,993 | ✅ 已回滚 | — |
| `pylint-dev__pylint-7114` | `budget_exhausted` | 12 / 49,328 | `budget_exhausted` | 12 / 65,666 | ✅ 已回滚 | — |
| `pylint-dev__pylint-7080` | **success** | 10 / 46,660 | **success** | **8 / 44,698** | — | **Req -20.0%，Tok -4.2%** |
| `mwaskom__seaborn-3407` | `budget_exhausted` | 12 / 71,905 | `budget_exhausted` | 12 / 78,768 | ✅ 已回滚 | — |
| `mwaskom__seaborn-3190` | **success** | 12 / 64,976 | **success** | **10 / 60,484** | — | **Req -16.7%，Tok -6.9%** |
| `mwaskom__seaborn-2848` | **success** | 8 / 40,329 | **success** | **6 / 29,522** | — | **Req -25.0%，Tok -26.8%** |
| `sympy__sympy-24213` | **success** | 7 / 28,179 | **success** | **5 / 22,061** | — | **Req -28.6%，Tok -21.7%** |
| `sympy__sympy-24152` | **success** | 6 / 20,061 | **success** | **5 / 19,609** | — | **Req -16.7%，Tok -2.3%** |
| `sympy__sympy-24066` | **success** | 12 / 52,780 | **success** | **5 / 25,130** | — | **Req -58.3%，Tok -52.4%** |
| `sympy__sympy-23191` | `error` | 11 / 55,836 | `budget_exhausted` | 12 / 74,706 | — | — |
| `sympy__sympy-22714` | **success** | 9 / 45,359 | **success** | **7 / 37,894** | — | **Req -22.2%，Tok -16.5%** |
| `sympy__sympy-22005` | `budget_exhausted` | 12 / 47,473 | `budget_exhausted` | 12 / 71,231 | ✅ 已回滚 | — |
| `sympy__sympy-21627` | `budget_exhausted` | 12 / 72,091 | `budget_exhausted` | 11 / 77,675 | ✅ 已回滚 | — |
| `sympy__sympy-21614` | **success** | 11 / 46,241 | **success** | 11 / 56,374 | — | Req 持平 |
| `sympy__sympy-21612` | **success** | 11 / 73,764 | `budget_exhausted` | 11 / 75,451 | ✅ 已回滚 | 见第 5 节（撞 80k 上限） |
| `sympy__sympy-21171` | **success** | 7 / 29,472 | **success** | 7 / 40,544 | — | Req 持平 |
| `sympy__sympy-21055` | **success** | 9 / 46,397 | **success** | 12 / 63,542 | — | 多 1 轮迭代后通过 |

---

## 4. 关键工程优化实证：Thinking-Exhaustion Fallback（Before / After）

在首轮全量试跑前 9 个任务（`eval-results/swebench-lite-20-v5-pre-thinking-fallback-diagnostic`）时，遥测暴露了思考模型（`deepseek-flash` `thinking=auto`）在 Agent 循环中的典型生产级故障：
- **故障现象**：当模型在复杂补丁步思考长度耗尽 `max_output_tokens`（原配置 `6144/8192`）时，API 返回空 `content` 且无 `tool_calls`。旧版 `OpenAICompatibleProvider` 触发 `format_retry` 但仍保持 `thinking=auto`，导致单步重试再烧一次思考预算：
  - `pallets__flask-5063--harness-v5` 第 8 步单步输出 `14,779` tokens；
  - `pylint-dev__pylint-7114--baseline` 单题触发 3 次空响应重试，输出高达 `35,485` tokens（单题成本飙升至 `\$0.0507 ≈ ¥0.36`）并直接耗尽预算。
- **工程修复（`repofix/provider.py` v5.1）**：
  1. 在 `OpenAICompatibleProvider.next_action` 检测空响应（`not content.strip() and not tool_calls`），重试时自动降级 `extra_body={"thinking": {"type": "disabled"}}` 并写入 `thinking_fallback:disabled` 诊断事件；
  2. 将单步输出上限收紧为 `3072`（常规动作）/ `4096`（补丁动作），消除单步失控长思考。
- **实测收益**：
  - 全量 40 轮中共触发 **26 次** Thinking-Exhaustion Fallback 成功挽救；
  - 账户实扣单轮均价由 **`¥0.179/轮`**（修复前 8 轮实扣 `¥1.43`）降至 **`¥0.114/轮`**（修复后 40 轮实扣 `¥4.55`），**单轮真实成本直降 `-36.3%`**，单位时间吞吐提升约 **`+50%`**。

---

## 5. 深度消融洞察：为何 `harness_v5` 更快、更省轮次且 0 脏回滚，但总 Pass@1 少 2 题？

本实验没有人为挑选参数掩盖差异，而是忠实暴露了一个在真实生产 Agent Infra 中非常关键的 **Context-Seeding vs Token-Budget & Prefix-Cache Trade-off**：
1. **在 11 道双解题中，`harness_v5` 优势显著**：8/11 题显著减少 LLM 轮次与 Token（`sympy-24066` 从 `12 req / 52.8k tok` 压缩到 `5 req / 25.1k tok`，`flask-4045` 从 `10 req / 33.4k tok` 压缩到 `6 req / 21.7k tok`），平均轮次下降 **-18.8%**、成功解题耗时下降 **-25.3%**；且 8/8 修改失败仓库实现 **100% 事务级干净回滚**（对比 `baseline_naive` 遗留 6 个脏仓库）。
2. **仅有的 2 题差异（`pylint-7993`、`sympy-21612`）全部死于 `80,000` 硬 Token 上限**：
   - `pylint-7993--harness-v5` 在 `79,903 / 80,000` tokens 时触发 `token_budget_reserve` 提前终止，而 `baseline_naive` 在 `63,527` tokens 通过；
   - `sympy-21612--harness-v5` 在 `75,451 / 80,000` tokens 时触发 `token_budget_reserve` 提前终止，而 `baseline_naive` 在 `73,764` tokens 通过。
   - **根因**：`seed_failure_context=true` 在第 1 步一次性注入 4 个大块源码/回溯（`~8k chars`），叠加 `verify_after_patch=true` 每次失败测试附加完整 pytest traceback，不仅提高了多轮失败迭代的累计 Token，还使 Prompt Cache 命中率从 `33.4%` 降至 `28.2%`。
3. **可落地的下一阶段优化方向**：
   - 保持 `verify_after_patch` 与 `rollback_on_failure` 常开（稳定收益：`-18.8%` 轮次、`-25.3%` 解题耗时、0 脏仓库）；
   - 将 `seed_failure_context` 与 post-patch 失败回溯改为 **尾部断言摘要裁剪（Tail-only Assertion Digest）+ 固定前缀分离注入**，在不破坏 Prompt Cache 前缀命中的前提下兼顾高首步命中与长程预算余量。
