---
name: iterate
description: "全局常驻自主自迭代引擎（默认双层总管窗 + Gen 1..N 工兵窗自动无损换棒与完成自动归档回收 + 事件驱动看门狗/抗重启保活 + 停滞/震荡熔断 + 三阶段硬钩子 + 双终态验收）。触发：/iterate、/iterate status、/iterate handoff、/iterate review、/iterate steer、/iterate archive、/iterate stop、「开启自迭代」「自主迭代」「无限接力攻关」。"
---

# `/iterate` — 全局常驻自主自迭代总控（V2.2）

> 任意工作区即敲即用。引擎位于 `~/.gemini/config/tools/auto_iterate.py`（Windows：`"$HOME/.gemini/config/tools/auto_iterate.py"`），配套三阶段全局钩子 `hooks/iterate_guard.py`（普通对话 O(1) 零打扰）与零 Token 抗重启保活网关 `tools/auto_iterate/sidecar_gate.py`。

## 1. 快速命令路由

| 用户输入 | 动作 |
| :--- | :--- |
| `/iterate [目标与标准]` | 默认启动**双层总管模式**：当前窗留任轻总管，新开 `Gen 1` 工兵窗 + 后台看门狗（省窗加 `--mode single`） |
| `/iterate status [slug]` | 运行 `list` 或 `check --slug <slug>`（严格 `≤ 12` 行超精简体检） |
| `/iterate handoff [slug]` | 刷新 `handoff.md` 快照并无损交棒 `Gen N+1` |
| `/iterate review [slug]` | 总管独立复核 `PENDING_REVIEW`，拍板 `approve`（`done`/`exhausted`）或 `reject` 派下棒 |
| `/iterate steer <纠偏>` | 写入中途纠偏指令（可选 `--handoff-now` 立即切棒） |
| `/iterate archive [slug]` | 运行 `archive [--slug <slug> \| --all] [--dry-run]`（一键无损归档回收已完成/已交棒工兵窗） |
| `/iterate stop [slug]` | 写 `STOP_ITERATE` 急停、退出看门狗、执行 `--on-cleanup-cmd` 止损并自动归档已结束工兵窗 |

## 2. 启动 `/iterate`（总管窗流程）

1. **对齐 4 要素（已聊清直接提取不啰嗦）**：
   - 目标、验收标准、可选 `--verify-cmd` 与 `--goal-dir higher|lower`
   - 硬约束、`--freeze <文件>`（SHA-256 + `PreToolUse` 事前硬拦截）
   - `--watch-dir`、`--cleanup` 与可选 `--on-cleanup-cmd`（仅在 `stop`/`budget_paused`/`approve` 触发，**绝不在短暂服务端重启时误杀在跑长作业**）
   - 硬止损预算（默认 `--max-hours 12`、`--max-gen 20`，可选 `--max-total-tokens`）
2. **初始化并拉起 `Gen 1` + 看门狗**：
   ```powershell
   # Windows PowerShell（macOS / Linux 将 "$HOME" 替换为 "$HOME" 即可通用）
   python -B "$HOME/.gemini/config/tools/auto_iterate.py" init \
     --slug "<slug>" --title "<短标题>" --goal "<总目标>" --acceptance "<验收红线>" \
     --verify-cmd "<可选命令>" --goal-dir higher --freeze "<冻结文件>" \
     --watch-dir "<产物目录>" --cleanup "<清理项>" --on-cleanup-cmd "<止损命令>" --next-step "<Gen 1 首步>"
   ```
3. **总管值守与服务端重启自愈**：
   - `schedule` 每 20–25 分钟只跑 `check --slug <slug>`；见 `REVIEW! : PENDING` 必须亲自验产物与指标后再 `approve`/`reject`。
   - 服务端重启若导致看门狗断连，常驻保活 `iterate-watchdog-keepalive`（每 5 分钟零 Token 检查）会自动复活；也可随时在任意窗执行 `auto_iterate.py revive` 一键复活全部活跃任务看门狗。
   - **已完成窗口自动归档回收（默认开启，`init --no-auto-archive` 可关）**：`handoff` 换棒后立即无损归档旧工兵窗（`UpdateConversation(pinned=False, archived=True)`），`approve`/`stop` 回收全部已结束工兵窗，`watchdog` 后台补归档兜底（最多重试 3 次，失败不计看门狗断线）；**严禁删会话**，且硬保护总管窗、在跑活跃工兵窗、跨任务共用窗及单窗模式当前在读窗（`--include-self` 显式放行）。

## 3. 工兵窗（`Gen 1..N`）铁律

1. **假设驱动 + 抗震荡记录**：每轮必跑 `log-round`（传 `--score` + `--auto-git-hash` 自动裁定 `delta` 并防 A→B→A 震荡/同 SHA 踏步）；触发 `PIVOT_REQUIRED` 先会诊换架构再 `clear-pivot`；大改前用 `snapshot --action save|restore|list`（禁自动 `git commit`）。
2. **事件驱动等待租约 + 远程云算力防空烧**：
   - 休眠等长作业前必跑 `heartbeat --wait-sec <秒> --wait-done-file <标记> [--wait-log-file <日志> --wait-log-pattern "---DONE---"] [--wait-pid <PID>]`；命中完成信号后看门狗**立刻提前解租**，无需傻睡到租约到期。
   - 远程 GPU / 训练 / 构建等长作业应脱离对话会话后台运行（如 `nohup`/`tmux`），把日志落盘并配置结束自动释卡/停机，确保结案或止损时核验零残留付费资源。
3. **严禁对工兵窗敲 `/compact`（一律 `handoff` 换棒）**：软线 `≥ 400k / 150 步` 或冷续 `≥ 320k & >5m` 边界交棒；硬线 `≥ 460k / 200 步` 2–3 步内交棒后立停（旧棒写入将被 `PreToolUse` 硬拦截）。若误敲 `/compact` 导致暂停，看门狗 90s 内自动接棒。
4. **禁自判结案与篡改基准**：双层模式 `approve` 锁定仅总管可用；`submit-review` 强跑 `--verify-cmd`。
5. **代码与批处理协同**：大型重构、批量修补、单测或同类机械操作优先借助外部编码代理或带断点续跑的本地脚本执行；涉及隐私或敏感数据时严禁外发，主窗专注架构定界、门禁复核与迭代决策。
