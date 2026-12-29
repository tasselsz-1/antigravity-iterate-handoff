# Task Plan: <任务名称>

- **Task Slug:** `<task-slug>`
- **Created:** `YYYY-MM-DD HH:MM`
- **Updated:** `YYYY-MM-DD HH:MM`
- **Current Phase:** `Phase 1`

## Goal
用 1–3 句话写清最终交付目标与可验证的验收标准。

## Hard Constraints (不可违背红线 — 防 `/compact` 失忆)
- [约束 1，例如：不修改公共 API 签名 / 严禁覆盖生产配置]
- [约束 2，例如：所有改动需通过单元测试]

## Phases

### Phase 1: Requirements & Discovery
- [ ] 对齐目标、范围与约束
- [ ] 摸排关键文件/资料，沉淀至 `findings.md`
- **Status:** `in_progress`

### Phase 2: Implementation / Batch Execution
- [ ] 拆分子步骤（每步可独立验证、可幂等重试）
- [ ] 执行微批改动并实时登记产物
- **Status:** `pending`

### Phase 3: Verification & Delivery
- [ ] 运行测试/核验脚本（完整日志落 `logs/`）
- [ ] 核对全部产物真实非空并完成收口
- **Status:** `pending`

## Verified Artifacts (已验证落盘产物)
> 登记相对工作区根目录或绝对路径；完结门禁会逐项校验文件存在且非空。

| Artifact Path | Phase | Verification Note |
| :--- | :--- | :--- |
| `path/to/output.ext` | Phase 2 | 已生成并核验 |

## Decisions Made
| Decision | Rationale |
| :--- | :--- |
| [已拍板方案] | [决策依据] |

## Errors Encountered (3-Strike Tracking)
| Error | Attempt | Resolution / Next Strategy |
| :--- | :--- | :--- |
| [报错摘要] | 1 | [已采取的修复或切换方案] |
