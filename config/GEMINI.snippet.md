## 长任务连续性与自主自迭代规则（推荐追加至 `~/.gemini/config/GEMINI.md`）

- **分断式制作（`/handoff` + `/resume` + `long-task-continuity`）**：多阶段、`≥ 3` 步或批量任务按需读取 `skills/long-task-continuity/SKILL.md`，在 `.agent-tasks/<slug>/` 维护 `task_plan.md` / `findings.md` / `progress.md` / `handoff.md` 四文件外化状态（单步问答与小改免建档）。同类机械操作 `≥ 8` 项写带“跳过已完成 + JSONL 断点”的本地脚本，禁止手摇循环。
- **常驻自迭代（`/iterate`）**：需多轮自主攻关“直到达标或实证路线无解”的任务直接用 `/iterate`（`skills/iterate/SKILL.md`）：默认当前窗留任轻量总管 + 另开 `Gen 1..N` 工兵窗 + 事件驱动看门狗 + 钩子按阶段边界无损换棒 + 停滞/震荡熔断 + 双层独立验收（对普通非迭代对话 O(1) 零打扰）。
- **单步控长与上下文边界**：超过 ~200 行的代码或长文档采用「先落骨架 + 分段编辑/追加」，长命令日志重定向到文件。收到软提醒（`300k`）或上下文迫近 `380k` / 空闲超过 5 分钟冷续大窗（`≥ 240k`）时，在自然边界收口并提示 `/compact` 或 `/handoff` → 新窗 `/resume`。
