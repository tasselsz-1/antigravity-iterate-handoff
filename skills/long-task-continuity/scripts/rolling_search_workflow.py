"""
Antigravity `run_workflow` 持续滚动检索分班模板（专用于找视频 / 翻页筛素材 / 批量调研）

适用场景：
  - 仅用于“持续滚动检索”类任务（无跨阶段复杂设计语境、依赖外部去重账本即可接力）。
  - 分阶段研发/创作/重构任务【禁止】使用本脚本做物理清零，应保留主会话语义连贯性，
    按双钩子门禁落盘后由用户执行 `/compact` 无损压缩续跑。

Args 参数示例（注意：run_workflow 的 agent(model=...) 仅接受枚举 "inherit"|"flash"|"flash_lite"|"pro"；
  一律填轻量档位别名 "flash"，严禁 "inherit"（会把检索班带到主窗 XHigh 重档））：
  {
    "task_slug": "find-demo-videos",
    "target_count": 10,
    "max_batches": 4,
    "worker_model": "flash",
    "criteria": "时长 15-60 秒、无水印、竖屏高清",
    "seed_keywords": ["关键词A", "关键词B", "关键词C", "关键词D"]
  }
"""

import json
from pathlib import Path

task_slug = args["task_slug"]
task_dir = Path(".agent-tasks") / task_slug
task_dir.mkdir(parents=True, exist_ok=True)
ledger_path = task_dir / "search_ledger.jsonl"

target_count = int(args.get("target_count", 10))
max_batches = int(args.get("max_batches", 4))
worker_model = args.get("worker_model", "flash")
criteria = args.get("criteria", "")
next_keywords = list(args.get("seed_keywords", []))


def load_ledger():
    hits, excluded, tried_kw = [], set(), set()
    if ledger_path.is_file():
        for line in ledger_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("kind") == "hit" and rec.get("url"):
                hits.append(rec)
            elif rec.get("kind") == "exclude" and rec.get("url"):
                excluded.add(rec["url"])
            elif rec.get("kind") == "keyword" and rec.get("value"):
                tried_kw.add(rec["value"])
    return hits, excluded, tried_kw


for batch_idx in range(1, max_batches + 1):
    hits, excluded, tried_kw = load_ledger()
    if len(hits) >= target_count:
        log(f"已凑齐目标 {len(hits)}/{target_count}，自动结束。")
        break

    batch_kw = [k for k in next_keywords if k not in tried_kw][:2]
    if not batch_kw:
        batch_kw = [f"围绕「{criteria}」扩展新检索词（避开已试词）"]

    phase(f"第 {batch_idx}/{max_batches} 班检索（已命中 {len(hits)}/{target_count}）")
    seen_urls = [h["url"] for h in hits] + list(excluded)
    prompt = (
        f"你是 L3 独立检索工兵（第 {batch_idx} 班），只执行本班配额后立即交棒，严禁无限滚动。\n"
        f"目标筛选标准：{criteria}\n"
        f"本班关键词（硬上限 ≤ 2 个词 / ≤ 5 次翻页 / ≤ 6 条深看）：{batch_kw}\n"
        f"已命中或已排除 URL（跳过勿重看，共 {len(seen_urls)} 条）：{seen_urls[-40:]}\n"
        f"已试关键词：{sorted(tried_kw)}\n\n"
        f"要求：能用脚本/CLI 拉元数据列表优先用脚本；完成后直接通过 finish 返回本班新增命中项、排除 URL 与建议下一班新关键词。"
    )
    schema = {
        "type": "object",
        "properties": {
            "tried_keywords": {"type": "array", "items": {"type": "string"}},
            "new_hits": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string"},
                        "title": {"type": "string"},
                        "note": {"type": "string"},
                    },
                    "required": ["url", "title"],
                },
            },
            "excluded_urls": {"type": "array", "items": {"type": "string"}},
            "next_keywords": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["tried_keywords", "new_hits", "excluded_urls", "next_keywords"],
    }
    res = await agent(prompt, schema=schema, role=f"L3-检索班#{batch_idx}", model=worker_model)

    existing_hit_urls = {h["url"] for h in hits}
    with ledger_path.open("a", encoding="utf-8") as fh:
        for kw in res.get("tried_keywords", []):
            fh.write(json.dumps({"kind": "keyword", "value": kw}, ensure_ascii=False) + "\n")
        for item in res.get("new_hits", []):
            if item["url"] not in existing_hit_urls:
                existing_hit_urls.add(item["url"])
                fh.write(json.dumps({"kind": "hit", **item}, ensure_ascii=False) + "\n")
        for u in res.get("excluded_urls", []):
            fh.write(json.dumps({"kind": "exclude", "url": u}, ensure_ascii=False) + "\n")

    next_keywords = res.get("next_keywords", [])
    hits_now, _, _ = load_ledger()
    log(f"第 {batch_idx} 班结束：累计命中 {len(hits_now)}/{target_count}，账本已落盘 {ledger_path}")

final_hits, _, _ = load_ledger()
print(json.dumps({"total_hits": len(final_hits), "ledger": str(ledger_path)}, ensure_ascii=False))
