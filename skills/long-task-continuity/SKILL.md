---
name: long-task-continuity
description: 长任务防断流、.agent-tasks/四文件状态外化与5-Question断点续跑。触发：「长任务」「防断流」「断点续跑」「继续刚才的任务」「接力」「保存进度」「pwf」或≥3阶段批量任务。
---

# 全局长任务防断流与断点续跑（AGY 改造版）

> 底座来源：改造自开源项目 [OthmanAdi/planning-with-files](https://github.com/OthmanAdi/planning-with-files)（MIT），完整保留其 Manus 风格文件外化工作记忆与防失忆协议，融合主动交接棒与 **Google Antigravity（跨平台 / `/compact` / 子代理 / `unexpected EOF` 断流）** 专项防线。详见 [ATTRIBUTION.md](./ATTRIBUTION.md)。

核心原则：**上下文窗口 = 易失内存（随时可能断流或压缩），磁盘文件 = 持久化硬盘**。

---

## 0. 适用边界与目录约定

- **不抢占专用流程**：若当前任务已命中项目专属分棒/状态机 Skill，**严格沿用该专用 Skill**，严禁另建 `.agent-tasks/` 制造双源冲突。
- **不污染项目根目录**：统一收拢到当前工作区的 **`.agent-tasks/<task-slug>/`** 下（支持同仓库多任务隔离）；若当前无工作区，则写入本次会话 Artifact 目录的 `tasks/<task-slug>/`。**严禁把任务进度写进全局 Skill 目录！**
- **零沙箱摩擦**：日常维护状态文件直接使用原生 `write_file` / `edit_file` / `read_file`，免跨目录脚本审批弹窗。需要自动跑完结门禁、多任务巡检或自动渲染交接单时，再按需调用 [scripts/pwf_guard.py](./scripts/pwf_guard.py)（或将其拷入 `.agent-tasks/` 运行）。

---

## 1. 四文件外化工作记忆（三件套 + 交接棒）

在 `.agent-tasks/<task-slug>/` 下维护：

| 文件 | 职责 | 更新时机 |
| :--- | :--- | :--- |
| `task_plan.md` | 总目标、**不可违背的硬约束**、分阶段清单（`pending` / `in_progress` / `complete` / `blocked`）、已验证产物表、决策表、错误记录表 | 开工先建 + 每微批必更新 |
| `findings.md` | 调研发现、文件定位、子代理落盘结论、技术选型依据、踩坑避雷 | 遵守 **2-Action Rule** 实时写入 |
| `progress.md` | 按时间/会话记录的操作流水、测试结果与改动清单 | 每微批结束或遇错追加 |
| `handoff.md` | **（AGY 新增）** ≤ 60 行的一页纸交接棒，供 `/compact` 或新窗 10 秒接棒 | 里程碑收口 / 上下文偏重 / 准备换窗时刷新 |
| `logs/` | **（AGY 新增）** 长命令、编译、测试的完整日志重定向目录 | 执行高输出命令时写入 |

标准模板：[task_plan.md](./templates/task_plan.md) · [findings.md](./templates/findings.md) · [progress.md](./templates/progress.md) · [handoff.md](./templates/handoff.md)。

---

## 2. 源自 `planning-with-files` 的七大核心铁律

1. **Create Plan First（先建档再动手）**：动正式代码或批处理前，先落盘 `task_plan.md`（目标、验收标准、硬约束、微批 Phase）。
2. **The 2-Action Rule（两步必落盘）**：每连续执行 **2 次**浏览/搜索/读大文件/看图操作后，必须立即把关键发现提炼写入 `findings.md`，防止断流或压缩后蒸发。
3. **Read Before Decide（决策前重读计划）**：做重大方案决策、跨文件重构或切换 Phase 前，重读一次 `task_plan.md`（目标 + 硬约束），对抗长会话目标漂移。
4. **Update After Act（微批即更新）**：每完成 1 个微批（1 个清晰子目标或 `3–5` 个独立条目），立即更新 `task_plan.md` 状态与 `Verified Artifacts` 表，并追加 `progress.md`。
5. **Log ALL Errors & 3-Strike Error Protocol（全量记错 + 三振出局）**：
   - **Attempt 1（定因修复）**：读懂报错、定位根因、针对性修复，记入 `task_plan.md` 的 Errors 表。
   - **Attempt 2（必须换路）**：若同错再现，**严禁原样重复同一失败动作**，必须换参数、工具或实现路径。
   - **Attempt 3（重审假设）**：质疑前置假设、查阅文档/资料或修改 `task_plan.md` 方案。
   - **3 次失败（强制停机）**：立刻停止盲试，落盘现场与已试方案，上报用户请示。
6. **Deterministic Completion Gate（确定性完结门禁）**：宣称任务完成前，必须确认所有 Phase 均为 `complete`、无未勾选 `- [ ]`，且 `Verified Artifacts` 表中登记文件均在磁盘真实存在且非空（可用 `pwf_guard.py check-complete` 自动核验）。
7. **反模式禁令**：严禁用聊天记忆替代落盘；严禁隐瞒报错默默重试；严禁把大段原始输出塞进主上下文。

---

## 3. AGY 专属防断流七大强化纪律（含程序门禁与三级分工）

1. **L1 主控把控细节 + 精开复用子代理（保精度 + 省冷启动）**：
   - **L1 主控（主对话窗口）**：1–15 步本地读查与小改动直接在热缓存主窗用 `read_file` + `edit_file` 完成，**不滥开短命子代理**；亲自负责方案设计、跨证据交叉比对、核心定稿与最终验收。
   - **L2 子主管（单环/单赛道负责）**：复杂大型任务需要拆环时，经 `define_subagent` + `invoke_subagent` 派发，负责单个 Phase 并将完整结论与依据落盘 `task_plan.md` / `findings.md` / `handoff.md`。
   - **L3 搜查与机械执行子代理（仅重度检索/批量审图/并行批处理时启用）**：
     - **多源网页/文档检索或大目录全扫** → 派内置只读 `research` 子代理（Model 传 `flash_lite` / `flash`，**严禁 `inherit`**；同主题续查用 `send_message` 复用）；
     - **批量审图（`≤ 4–6` 张/批）、网页翻页找素材（`≤ 2–3` 词 / `≤ 5` 页 / `≤ 6` 条深看/班）** → 派 `self` / `browser` 子代理（传 `flash`，严禁 `inherit`）；
     - **防失真硬规**：所有搜查子代理必须回传**原始证据（路径+行号、原文摘录、URL、实测数据）**，主控核验定稿。
2. **持续滚动型任务（找视频 / 翻页筛素材 / 持续调研）强制拆班 + 去重账本**：
   - **严禁在主窗口或单个浏览器/搜索子代理里无限滚动**。
   - **三步硬规**：
     1. **采集尽量脚本化**：能用脚本/命令行拉纯文本元数据列表存磁盘的，绝不在对话里逐页截图翻找；
     2. **外部去重账本**：在 `.agent-tasks/<task-slug>/search_ledger.jsonl` 记录**已试关键词/页码游标、已命中候选、已排除 URL**；
     3. **固定班次硬上限**：每班硬上限 **`≤ 2–3` 词** 或 **`≤ 5` 页** / **`≤ 6` 条深看**。可复用 [scripts/rolling_search_workflow.py](./scripts/rolling_search_workflow.py) 分班跑，或在主窗口每满 1 班立刻落盘账本与 `handoff.md` 收口。
3. **全局程序级双钩子（预算软提醒 + 自迭代守卫）**：
   - 全局 `~/.gemini/config/hooks.json` 挂载：
     - `PreInvocation`（`context_budget_guard.py`）：`300k` 软提醒、`380k` 高危换窗提醒、`≥240k` 且空闲 >5 分钟冷续预警（单轮 `≥40` 次 / 周期 `≥120` 次），默认仅提醒不锁工具（手动设 `AGY_GUARD_HARD_FUSE=1` 方启硬熔断；活跃 `/iterate` 工兵窗自动让位给 `iterate_guard.py`）。
     - `PreToolUse` + `PreInvocation` + `Stop`（`iterate_guard.py`）：普通对话 O(1) 零打扰；仅在活跃 `/iterate` 会话中负责冻结基准文件防改、旧棒防双脑写入、分级换棒提醒与有界防停摆拉回。
   - 收到软提醒后，在自然边界落盘并由用户决定 `/compact`、`/handoff` 或继续；换窗续跑口令：
     > `读取 .agent-tasks/<task-slug>/handoff.md 和 task_plan.md，核验产物后从断点继续`
4. **大批次代码化**：同类机械操作 `≥ 8` 项（批改文件、批量转码/抓取/校验），优先写自带“跳过已完成项 + JSONL 断点落盘”的本地脚本或调用 `run_workflow`，严禁主对话手摇循环。
5. **长日志截流**：长命令、编译、测试输出一律重定向至 `.agent-tasks/<slug>/logs/<phase>.log`（如 `> .agent-tasks/<slug>/logs/p2.log 2>&1`），只读末尾或报错摘要。
6. **读写分块与单步输出硬限防 `unexpected EOF`**：超大文件按行分段读；**大脚本/大文件（> ~200 行）严禁在重思考档位单回合一次吐完**，必须改为**「先落骨架 + 分 2–3 次追加/编辑」**或将纯代码编写外包给轻量档位子代理，把单步输出压在 **`≤ 3,000–4,000 tokens（< 60 秒）`** 内，避免撞上长流截断死循环。
7. **子代理轻量降档 + 并发控流**：大范围代码摸排、批量看图（单批 `≤ 4–6` 张）、长日志排错派发轻量档位子代理处理并把精简结论落盘 `findings.md`；重多模态并发控制在 `≤ 2` 路。

---

## 4. 断流 / 换窗后的 5-Question 零失忆续跑协议

用户在新会话、`/compact` 后或断流重连后要求“继续/续跑”时：

1. **定位任务**：查看 `.agent-tasks/` 下活跃任务（多个未完成时按更新时间列出简要进度请用户选）。
2. **最小上下文加载**：只读 `handoff.md`（若有）+ `task_plan.md` + `findings.md` + `progress.md` 末尾（不翻旧 `logs/`）。
3. **磁盘事实二次核验**：核实 `Verified Artifacts` 文件真实存在且非空，并重点检查断流前处于 `in_progress` 的阶段是否留有半截改动/语法残缺（如 `git status` 或快速校验）。
4. **通过 5-Question Reboot Test 再动手**：确认已从磁盘明确答出——① 我现在在哪（当前 Phase）② 下一步去哪（Next Action）③ 目标与硬约束是什么 ④ 已查明什么发现/坑点 ⑤ 已完成并验证了什么——随后跳过已完成项，从断点无缝续跑。

---

## 5. 按需参考与脚本

- 社区 AGY 断流排错速查（代理 60s 超时 / `fake-ip` / MCP / Git Worktree / JSONL 批处理续跑模板）：[references/agy-disconnect-playbook.md](./references/agy-disconnect-playbook.md)
- 跨平台零依赖断点核验与交接脚本：[scripts/pwf_guard.py](./scripts/pwf_guard.py)
- 上游来源与改造清单：[ATTRIBUTION.md](./ATTRIBUTION.md)
