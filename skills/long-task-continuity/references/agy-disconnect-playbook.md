# Antigravity (AGY) 长任务断流排错与批处理续跑速查

当反复遭遇 `unexpected EOF`、`Error: The stream was interrupted`、`Agent Terminated Due to Error` 或 `loadCodeAssist: EOF` 时，按本清单从快到慢排查。

---

## 1. 本地代理与网络层（国内环境头号诱因）

长任务或深度思考（如 XHigh）在首包（TTFT）或思考期存在静默窗口，常见代理节点 TCP 空闲超时为 **60 秒**，连接池复用半死连接会直接触发 `unexpected EOF`。

1. **Clash / Mihomo DNS 调整**
   - 优先将 DNS `enhanced-mode` 从 `fake-ip` 切换为 **`redir-host`** 后重启代理与 AGY；
   - 若必须保留 `fake-ip`，将以下域名加入 `fake-ip-filter`：
     - `daily-cloudcode-pa.googleapis.com`
     - `*.googleapis.com`
2. **锁定单节点**：关闭代理的“自动测速 / 负载均衡（url-test / load-balance）”，防止流式长连接中途切节点导致重置。
3. **排查中转 / 第三方辅助工具**
   - 若使用 `sub2api`、`CLIProxyAPI`、`antigravity-proxy`、`antigravity-tools` 等，优先升级到最新版（修复上游 `keepalive` 转发与空流卡死），并将连接池 `IdleConnTimeout` 缩短至 `30s–45s`；排查时先停掉辅助工具仅跑原生 AGY。
   - Go 工具链遇到顽固 HTTP/2 流重置时，可尝试环境变量 `GODEBUG=http2client=0` 回落 HTTP/1.1 测试。
4. **放行本地杀软 / 防火墙**：排查是否对 `127.0.0.1` 或 HTTPS 长流执行 TLS 深度扫描。
5. **保持系统常醒**：在 Antigravity 设置（App Settings）开启 **Keep computer awake** 与 **Run in background**，同时避免 Windows 自动休眠断网。

---

## 2. 上下文、MCP 与特定仓库踩坑排查

- **MCP 噪音隔离**：高输出或卡死型第三方 MCP Server 易触发 Agent 静默终止；逐个禁用排查。
- **单轮瘦身与单步输出硬限**：避免一次读取 `> 5MB` 单文件、直接打印数千行终端日志；**大脚本/大文件（> ~200 行）严禁在 `Neon (XHigh)` 单回合一次吐完**（长思考 + 一次性吐大文件易达 `7.5k–10.6k` output tokens / `106–140s`，导致 8 次重试全部撞上同一条 ~2 分钟 `unexpected EOF` 死循环），改为**先落骨架 + 分 2–3 次 `Append`/`edit_file` 追加**或外包给 `Hydrogen`/轻量档位子代理写盘，把单步输出压在 **`≤ 3,000–4,000 tokens（< 60 秒）`** 内，并按模块拆批及时 `/compact`。
- **特定 Git 仓库秒退**：若仅在某个仓库打开即异常终止，检查 `.git/config` 是否存在其他工具写入的 `repositoryformatversion = 1` + `[extensions] worktreeConfig = true`，将其改回 `0` 并删除该段后重载窗口。

---

## 3. 大批次任务代码化断点续跑模板（`≥ 8` 项必用）

凡同类重复操作 `≥ 8` 项，严禁在主对话循环手工执行。直接在工作区写一个最小追加式 JSONL 断点脚本（`fsync` 落盘，崩在哪一项下次自动跳过）：

```python
import json
import os
from pathlib import Path

CKPT = Path(".agent-tasks/<task-slug>/batch.ckpt.jsonl")


def load_done() -> set[str]:
    if not CKPT.exists():
        return set()
    done = set()
    with CKPT.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if rec.get("status") == "done":
                done.add(rec["id"])
    return done


def mark(item_id: str, status: str, detail: str = "") -> None:
    CKPT.parent.mkdir(parents=True, exist_ok=True)
    with CKPT.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"id": item_id, "status": status, "detail": detail}, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def main(items: list[str]) -> None:
    done = load_done()
    for item_id in items:
        if item_id in done:
            continue
        try:
            # TODO: 幂等处理单项逻辑
            mark(item_id, "done")
        except Exception as exc:
            mark(item_id, "failed", str(exc))
            raise
```
