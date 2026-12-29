# Antigravity 自迭代与无损换窗交接套件 (`antigravity-iterate-handoff`)

[中文文档](./README.md) | [English Documentation](./README_EN.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)
[![Dependencies: Zero](https://img.shields.io/badge/Dependencies-Pure%20Stdlib-brightgreen.svg)](#安装与卸载)

面向 **Google Antigravity (AGY)** 的全局长任务连续性与自主自迭代基础设施，由两套可独立使用、亦可无缝协同的机制构成：

1. **`/iterate` 全局常驻自主自迭代引擎（V2.2）**：面向“需要多轮探索、实验、调优、验证，直到达标或实证路线无解”的无人值守长程攻关任务——提供**双层总管 + `Gen 1..N` 工兵自动无损换棒**、事件驱动看门狗、零 Token 抗重启保活、停滞/震荡熔断、SHA-256 冻结基准、确定性验收命令、完成工兵窗自动无损归档回收，以及三阶段全局硬钩子（普通对话 O(1) 零打扰）。
2. **`/handoff` + `/resume` + `long-task-continuity` 快捷换窗交接体系**：面向日常多阶段研发/批处理长任务——将易失对话上下文外化为 `.agent-tasks/<slug>/` 磁盘四文件（`task_plan.md` / `findings.md` / `progress.md` / `handoff.md`），配套 `PreInvocation` 上下文预算软提醒与冷缓存预警钩子，实现 **1–2 步极速收口、新窗只读核验、5-Question 零失忆接力**。

---

## 为什么需要这套工具？

在长程 Agent 研发与批量工程任务中，仅依赖单窗口 `/compact` 会面临 4 个结构性痛点：

| 痛点 | 传统单窗 `/compact` 的问题 | 本套件的工程解法 |
| :--- | :--- | :--- |
| **长会话失真与断流** | 反复压缩 3–4 次后硬约束漂移；上下文飙升至 `380k–450k+` 或空闲 >5 分钟冷续大窗极易触发 `unexpected EOF` 断流 | `context_budget_guard.py` 分级预警（`300k` / `380k` / `240k+5m`）；`/handoff` 极速落盘一页纸交接单；`/iterate` 严禁对工兵窗 `/compact`，直接在阶段边界无损换新棒 `Gen N+1` |
| **无人值守跑飞 / 停摆** | 单窗口卡死、误敲 `/compact` 暂停、等待远程训练超时被误杀、服务端重启后任务失联 | `watchdog.py` 事件驱动看门狗 + `wait_lease` 完成信号提前唤醒 + 90s 误压缩自动抢救 + `sidecar_gate.py` 每 5 分钟零 Token 抗重启复活 |
| **原地打转 / 篡改测试** | Agent 反复 A→B→A 震荡、修改评测基准凑分、未跑通验收就自宣完成 | `log-round` 自动计算指标增量与 Git SHA 抗震荡，触发 `PIVOT_REQUIRED` 强制换架构；`--freeze` 文件 SHA-256 + `PreToolUse` 事前硬拦截；`submit-review` 强跑 `--verify-cmd`，双层模式锁定仅总管可 `approve` |
| **旧窗爆炸堆积** | 多棒接力后侧边栏塞满几十个已结束工兵会话，手动清理易误删 | 默认开启无损自动归档（`UpdateConversation(pinned=False, archived=True)`），永不删会话，且硬保护总管窗、活跃工兵窗与跨任务共用窗 |

---

## 整体架构

```mermaid
flowchart TB
    User["用户指令<br/>/iterate · /handoff · /resume"] --> Mode{"任务形态"}

    Mode -- "日常多阶段任务" --> Handoff["/handoff 极速落盘<br/>(≤60行 handoff.md + 三件套)"]
    Handoff --> Disk[".agent-tasks/&lt;slug&gt;/<br/>磁盘唯一事实源"]
    Disk --> Resume["/resume 新窗接力<br/>(只读核验 + 5-Question)"]
    CBG["hooks/context_budget_guard.py<br/>PreInvocation 软提醒 &amp; 冷缓存预警"] -. "300k / 380k / 240k+5m" .-> Handoff

    Mode -- "无人值守长程攻关" --> Sup["总管窗 Supervisor<br/>init / check(≤12行) / steer / approve / reject"]
    Sup --> Engine["tools/auto_iterate/<br/>状态机 · 锁 · 抗震荡 · 自动归档"]
    Engine --> Worker["工兵窗 Gen 1..N<br/>heartbeat · log-round · handoff · submit-review"]
    Worker <--> Disk
    IG["hooks/iterate_guard.py<br/>PreToolUse · PreInvocation · Stop"] -. "冻结防改 · 旧棒防双脑 · 边界换棒" .-> Worker
    WD["watchdog.py<br/>事件驱动后台看门狗"] -. "提前解租 · 卡死抢救 · 补归档" .-> Worker
    SC["sidecars/iterate-watchdog-keepalive<br/>每 5 分钟零 Token 抗重启保活"] -. "失联直连复活 / 冷却回退" .-> WD
```

---

## 核心功能详解

### 一、`/iterate` 全局常驻自主自迭代引擎（V2.2）

#### 1. 双层总管架构（默认）与单窗模式
- **双层总管模式（默认）**：当前对话窗留任轻总管（Supervisor），仅做立项、每 20–25 分钟跑 `check`（严格 `≤ 12` 行超精简输出）、下发 `steer` 纠偏与独立复核 `approve`/`reject`；所有探索、编码、实验与验证由全新工兵窗 `Gen 1..N` 接力完成。工兵无权自判结案。
- **单窗轻量模式（`--mode single`）**：适合希望省窗口的轻量任务，单窗自管并可在达标后直接 `approve`。

#### 2. 7 条快捷口令与 16 个完整 CLI 子命令

| 快捷口令 | 对应职责 |
| :--- | :--- |
| `/iterate [目标与标准]` | 对齐 4 要素（目标/验收、硬约束/冻结文件、产物与清理项、止损预算），拉起 `Gen 1` + 看门狗 |
| `/iterate status [slug]` | 运行 `list` 或 `check --slug <slug>`（`≤ 12` 行压缩体检摘要） |
| `/iterate handoff [slug]` | 刷新 `handoff.md` 并在阶段边界无损交棒 `Gen N+1`，自动归档旧工兵窗 |
| `/iterate review [slug]` | 总管独立复核 `PENDING_REVIEW`，核验产物与指标后拍板 `approve` 或 `reject` |
| `/iterate steer <纠偏>` | 写入中途方向纠偏（支持 `--handoff-now` 立即切棒生效） |
| `/iterate archive [slug]` | 运行 `archive [--slug <slug> \| --all] [--dry-run]` 无损归档已完成工兵窗 |
| `/iterate stop [slug]` | 写入 `STOP_ITERATE` 急停、退出看门狗、执行 `--on-cleanup-cmd` 止损并归档工兵窗 |

底层 CLI（`tools/auto_iterate.py`）全部 16 个子命令：
`init` · `heartbeat` · `log-round` · `clear-pivot` · `handoff` · `submit-review` · `approve` · `reject` · `steer` · `check` · `stop` · `archive` · `revive` · `watchdog` · `snapshot` · `list`

#### 3. 关键防翻车机制
- **抗震荡与停滞熔断（`log-round` + `clear-pivot`）**：传入 `--score` + `--auto-git-hash` 自动判定 `improved / flat / regressed`，检测 `A → B → A` 状态回跳与同 SHA 原地踏步；连续无提升达阈值自动置位 `PIVOT_REQUIRED`，倒逼先会诊换架构再继续；大改前可用 `snapshot --action save|restore|list` 保存/恢复工作树快照（不自动污染 `git commit`）。
- **基准文件冻结（`--freeze`）**：记录指定评测脚本/基准数据的 SHA-256；运行期由 `iterate_guard.py` 在 `PreToolUse` 事前硬拦截写入与危险 Shell 重定向，`submit-review` 时再次全量校验哈希。
- **确定性验收命令（`--verify-cmd`）**：工兵提交 `candidate_done` 时在工作区隔离环境强制执行验收命令（自动清洗敏感环境变量，默认超时 `300s`），退出码非零直接驳回提交。
- **事件驱动等待租约（`heartbeat --wait-sec`）**：等待训练/构建/批处理时声明 `--wait-done-file`、`--wait-log-file + --wait-log-pattern` 或 `--wait-pid`；看门狗检测到完成信号立即提前解租并唤醒工兵，不必空等到租约到期。
- **零 Token 抗重启看门狗保活（`sidecar_gate.py`）**：每 5 分钟纯 Python 检查 `auto_iterate_index.json`——无活跃任务或看门狗健康时毫秒级静默退出（零对话、零 Token）；仅在服务端重启导致看门狗失联时优先通过本机 RPC 零 Token 直接拉活，失败再按 15 分钟冷却回退 `flash_lite` 唤醒。
- **无损自动归档回收（`archive`）**：默认开启（`init --no-auto-archive` 可关）。只调 `UpdateConversation(pinned=False, archived=True)`，**永不删除对话**；严格保护总管窗、当前活跃工兵窗、其他任务共用窗以及单窗模式当前在读窗（除非显式 `--include-self`）。
- **默认阈值与硬止损预算**：
  - 换棒阈值：软线 `400k tokens / 150 步` · 高危硬线 `460k tokens / 200 步` · 冷续预警 `≥ 320k tokens & 空闲 > 5 分钟`
  - 止损默认：`--max-hours 12`、`--max-gen 20`、可选 `--max-total-tokens`；耗尽时自动进入 `budget_paused` 并按需触发 `--on-cleanup-cmd`。

---

### 二、`/handoff` + `/resume` + `long-task-continuity` 快捷换窗交接体系

> `long-task-continuity` 底座改造自开源项目 [OthmanAdi/planning-with-files](https://github.com/OthmanAdi/planning-with-files)（MIT），完整保留其 Manus 风格文件外化工作记忆与防失忆协议，并针对 Antigravity 的 `/compact`、多子代理、跨平台与长流断连进行了深度工程化扩展。

#### 1. `.agent-tasks/<task-slug>/` 四文件外化工作记忆
| 文件 | 作用 |
| :--- | :--- |
| `task_plan.md` | 总目标、不可违背硬约束、分阶段状态（`pending` / `in_progress` / `complete` / `blocked`）、已验证产物表、决策表、3-Strike 错误追踪表 |
| `findings.md` | 调研发现、原始文件行号与数据依据、子代理落盘摘要、踩坑避雷清单（遵守 **2-Action Rule**） |
| `progress.md` | 按会话追加的进度流水、测试命令与日志定位、5-Question 自检快照 |
| `handoff.md` | **≤ 60 行一页纸交接棒**（原话保留硬约束、精确断点、已验证路径清单、待核风险与 Next Action） |
| `logs/` | 高输出命令/测试/构建的完整日志重定向目录，防止原始日志撑爆上下文 |

#### 2. 极速收口与零失忆接力闭环
- **`/handoff [slug]`**：立即停手禁止节外生枝 → 单回合并行落盘四文件（原话保留硬约束）→ 立即停机并输出新窗口接力口令 `/resume <task-slug>`。
- **`/resume [slug | handoff.md | 旧会话ID]`**：最小上下文读取交接单 → 立即派发只读 `research` 子代理核验磁盘真实文件、半截改动与残留状态 → 主控通过 **5-Question Reboot Test**（在哪 / 去哪 / 目标与红线 / 已学坑点 / 磁盘实测产物）后跳过已完成项无缝继续；还支持传入旧 `transcript.jsonl` 抢救未落盘断流会话。
- **零依赖辅助脚本 `pwf_guard.py`**：
  ```bash
  python -B ~/.gemini/config/skills/long-task-continuity/scripts/pwf_guard.py init my-task --title "API 重构" --goal "完成无破坏迁移并通过单测"
  python -B ~/.gemini/config/skills/long-task-continuity/scripts/pwf_guard.py status
  python -B ~/.gemini/config/skills/long-task-continuity/scripts/pwf_guard.py handoff my-task --next "完成 Phase 2 回归测试"
  python -B ~/.gemini/config/skills/long-task-continuity/scripts/pwf_guard.py check-complete my-task
  ```
- **附赠防断流参考与模板**：
  - `references/agy-disconnect-playbook.md`：长流 `unexpected EOF` 排错清单（代理 60s 空闲超时、`fake-ip`、HTTP/2 重置、单步输出控长与 JSONL 幂等断点模板）。
  - `scripts/rolling_search_workflow.py`：面向持续翻页检索/筛素材任务的 `run_workflow` 分班防膨胀模板（配外部 `search_ledger.jsonl` 去重账本）。

---

### 三、全局双钩子契约（Fail-Open 零侵入设计）

两份钩子均为纯 Python 标准库编写，单次调用超时 `5s`，任何内部异常均 fail-open（输出 `{}` 或 `{"decision":"allow"}`），绝不卡死正常对话。

| 钩子脚本 | 挂载事件 | 默认行为与阈值 | 环境变量覆盖 |
| :--- | :--- | :--- | :--- |
| `hooks/context_budget_guard.py` | `PreInvocation` | 软提醒 `≥ 300k tokens` · 高危换窗 `≥ 380k tokens` · 冷缓存预警 `≥ 240k & 空闲 > 5m` · 单轮 `≥ 40` 次 · 周期 `≥ 120` 次；**默认仅注入提醒、不锁工具**；活跃 `/iterate` 工兵窗自动让位 | `AGY_GUARD_TOKEN_LIMIT`、`AGY_GUARD_URGENT_LIMIT`、`AGY_GUARD_IDLE_CACHE_TOKENS`、`AGY_GUARD_IDLE_TTL_SEC`、`AGY_GUARD_TURN_LIMIT`、`AGY_GUARD_CYCLE_CALLS`、`AGY_GUARD_HARD_FUSE=1`（可选硬熔断） |
| `hooks/iterate_guard.py` | `PreToolUse` / `PreInvocation` / `Stop` | 普通非迭代对话查 `auto_iterate_index.json` **O(1) 毫秒放行**；活跃 `/iterate` 会话中：`PreToolUse` 硬拦截修改 `--freeze` 文件与旧棒写入防双脑，`PreInvocation` 分级触发边界换棒/停滞提醒/离线看门狗告警，`Stop` 尊重 `wait_lease` 并提供最多 2 次有界防停摆拉回 | `AGY_GLOBAL_CONFIG_ROOT`、`AGY_AUTO_ITERATE_INDEX` |

---

## 安装与卸载

**前置要求**：Python 3.10+（零第三方依赖），已安装 Google Antigravity。

### 1. 一键安装（Windows / macOS / Linux 通用）

```bash
git clone https://github.com/tasselsz-1/antigravity-iterate-handoff.git
cd antigravity-iterate-handoff

# 先预览安装动作（不修改任何文件）
python install.py --dry-run

# 正式安装到 ~/.gemini/config（自动备份并安全合并 hooks.json，保留你原有的其他钩子）
python install.py
```

常用参数：
- `--config-dir <path>`：指定自定义 Antigravity 全局配置目录（默认 `~/.gemini/config`）
- `--python <path>`：指定写入 `hooks.json` 与 `sidecar.json` 的 Python 解释器路径（默认当前 `sys.executable`）
- `--tz <IANA时区>`：指定保活 Sidecar 的 Cron 时区（默认 `Asia/Shanghai`，如 `UTC`、`America/New_York`）
- `--no-sidecar`：不安装每 5 分钟抗重启保活 Sidecar
- `--skip-hooks`：不修改 `hooks.json`（稍后可参考 `config/hooks.example.json` 手动配置）

可选：将 [`config/GEMINI.snippet.md`](./config/GEMINI.snippet.md) 中的精简规则追加到 `~/.gemini/config/GEMINI.md`，重启 Antigravity 或新开会话即可生效。

### 2. 安全卸载

```bash
python install.py --uninstall
```
仅移除本套件安装的文件与 `hooks.json` 中对应的两个键（先自动备份），不触碰你原有的自定义钩子或其他 Skill。

---

## 快速上手示例

### 场景 A：启动无人值守 `/iterate` 攻关
在任意工作区直接发送：
```text
/iterate 将 tests/ 下的推理延迟从 420ms 优化到 < 150ms，保持准确率 >= 99.2%；
冻结 eval/benchmark.py 与 eval/golden.json 不允许修改；
验收命令：pytest -q && python eval/benchmark.py --check
```
当前窗口自动成为轻总管，初始化 `.agent-tasks/<slug>/` 并拉起 `Gen 1` 工兵窗与后台看门狗；你可随时用 `/iterate status` 查看进度、用 `/iterate steer <想法>` 中途纠偏、达标后 `/iterate review` 验收拍板，或 `/iterate stop` 一键急停。

### 场景 B：日常开发长对话无损换窗
1. 当收到 `context_budget_guard` 的 `300k / 380k` 软提醒或想中场存盘时，直接发送：
   ```text
   /handoff auth-refactor
   ```
2. 老窗口 1–2 步内并行落盘四文件并停机；你开一个**全新窗口**输入：
   ```text
   /resume auth-refactor
   ```
3. 新窗口先读交接单并派只读子代理核验磁盘现状，确认 5-Question 后跳过已完成项直接从断点继续。

---

## 目录结构

```text
antigravity-iterate-handoff/
├── install.py                                 # 跨平台一键安装/卸载脚本（自动备份合并 hooks.json）
├── LICENSE                                    # MIT 协议（含上游 planning-with-files 署名）
├── README.md / README_EN.md                   # 中英文完整文档
├── config/
│   ├── hooks.example.json                     # hooks.json 脱敏配置模板
│   ├── sidecar.template.json                  # 抗重启看门狗保活 Sidecar 模板
│   └── GEMINI.snippet.md                      # 推荐追加至全局 GEMINI.md 的规则片段
├── tools/
│   ├── auto_iterate.py                        # /iterate CLI 入口
│   └── auto_iterate/
│       ├── __init__.py
│       ├── cli.py                             # 16 个子命令解析
│       ├── conv_api.py                        # 本机 ConversationService RPC、Transcript 解析与交棒 Prompt
│       ├── engine.py                          # 核心状态机、抗震荡、冻结校验、验收命令、预算与自动归档
│       ├── sidecar_gate.py                    # 零 Token 抗重启看门狗保活前置网关
│       ├── store.py                           # 原子 JSON 落盘、互斥文件锁、O(1) 活跃索引与 CSRF 脱敏
│       └── watchdog.py                        # 事件驱动后台看门狗（提前唤醒、误压缩抢救、补归档）
├── hooks/
│   ├── context_budget_guard.py                # PreInvocation 预算软提醒 & 冷缓存预警钩子
│   └── iterate_guard.py                       # /iterate 三阶段硬钩子（PreToolUse / PreInvocation / Stop）
├── skills/
│   ├── iterate/SKILL.md                       # /iterate 总控与工兵规则卡
│   ├── handoff/SKILL.md                       # /handoff 极速收口 Skill
│   ├── resume/SKILL.md                        # /resume 核验与 5-Question 续跑 Skill
│   └── long-task-continuity/                  # 四文件外化记忆、断流排错、pwf_guard 与滚动检索模板
└── tests/
    ├── test_auto_iterate.py                   # /iterate 状态机/看门狗/保活/归档/并发回归测试
    ├── test_iterate_guard.py                  # iterate_guard 三阶段钩子与去重回归测试
    ├── test_context_budget_guard.py           # context_budget_guard 默认阈值/分级升级/硬熔断测试
    └── test_install_and_pwf.py                # install.py 安装卸载与 pwf_guard 生命周期端到端测试
```

---

## 运行单元测试

```bash
python -B -m unittest discover -s tests -v
```

---

## 隐私与安全设计

- **100% 本地运行、零外联遥测**：全部代码仅使用 Python 标准库；`/iterate` 仅通过本机回环地址与 Antigravity 本地 `ConversationService` 通信，不上传任何代码、对话记录或配置到第三方服务器。
- **凭据自动脱敏**：`store.py:redact_csrf` 与 `engine.py` 在写盘、写日志和执行 `--verify-cmd` 子进程前自动清洗 `ANTIGRAVITY_CSRF_TOKEN` 等运行时敏感令牌。
- **不含任何个人环境信息**：仓库已移除全部本地绝对路径、用户名、业务私有规则与运行时状态目录（`.state/`、`.agent-tasks/`），通过 `install.py` 在用户本机动态渲染路径。
- **无损归档不删数据**：自动归档仅取消置顶并标记 `archived=True`，所有历史会话完整保留在本地可供随时回溯。

## 开源致谢与协议

- 本项目以 **[MIT License](./LICENSE)** 开源。
- `skills/long-task-continuity` 的四文件工作记忆理念与七大执行铁律改造自 [OthmanAdi/planning-with-files](https://github.com/OthmanAdi/planning-with-files)（MIT），详见 [`skills/long-task-continuity/ATTRIBUTION.md`](./skills/long-task-continuity/ATTRIBUTION.md)。
