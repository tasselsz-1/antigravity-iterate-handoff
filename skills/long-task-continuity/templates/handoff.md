# Session Handoff: <任务名称>

- **Task Dir:** `.agent-tasks/<task-slug>/`
- **Updated:** `YYYY-MM-DD HH:MM`
- **Current Phase:** `Phase X` (`in_progress`)

## 1. Goal & Hard Constraints
- **Goal:** [一句话核心目标]
- **Must Not Break:** [最关键的 2–3 条硬约束]

## 2. Completed & Verified (跳过勿重做)
- [x] `Phase 1` — [一句成果摘要]
- **Key Artifacts:** `file1`, `file2`

## 3. Active Decisions & Pitfalls (防重踩坑)
- **Decision:** [已拍板方案]
- **Avoid:** [已失败方案/禁区]

## 4. Exact Next Action (断点第一刀)
1. 先核验磁盘：`[要检查的关键文件或 git status]`
2. 立即执行：`[明确、可执行的下一步动作]`

## 5. Resume Prompt (复制给新会话或 `/compact` 后使用)
> 读取 `.agent-tasks/<task-slug>/handoff.md` 和 `task_plan.md`，核验已落盘产物后，跳过已完成项，直接从上述 Next Action 继续。
