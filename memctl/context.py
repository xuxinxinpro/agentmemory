"""context.py —— 会话上下文（Context）。每次现算、用完即弃，从不写入记忆文件。

状态（分支、改动、看板、租约、举旗）全部从代码库与看板现算，不存进记忆。
"""
import os
import sqlite3
import subprocess
import time

from . import core, knowledge, search
from .shared import connect_shared_ro


def _git(root, *args):
    r = subprocess.run(["git", *args], cwd=root, capture_output=True,
                       encoding="utf-8", errors="replace")
    return r.stdout.strip() if r.returncode == 0 else ""


def build(root, cfg, *, task=None, k=5):
    role = os.environ.get("MEMCTL_ROLE", "agent")
    branch = _git(root, "branch", "--show-current") or "(detached)"
    out = ["# 会话上下文（现算，未落盘）",
           f"- 日期：{core.today()}  角色：{role}",
           f"- 分支：{branch}"]

    dirty = _git(root, "status", "--porcelain").splitlines()
    out += ["", "## 未提交改动", *(dirty[:20] or ["（无）"])]

    log = _git(root, "log", "-n", "8", "--oneline").splitlines()
    out += ["", "## 最近提交", *(log or ["（无）"])]

    todo = root / "TODO.md"
    items = ([ln.strip() for ln in todo.read_text(encoding="utf-8").splitlines()
              if ln.lstrip().startswith("- [ ]")] if todo.exists() else [])
    out += ["", "## 看板未完成（TODO.md）", *(items[:15] or ["（无）"])]

    flags = [f for f in knowledge.load_flags(root) if f.get("status") == "open"]
    out += ["", "## 未关闭举旗",
            *([f"- {f['section']}：{f['evidence'][:80]}（{f['by']}）" for f in flags[:10]]
              or ["（无）"])]

    con = core.connect(root, cfg)
    try:
        stale = knowledge.current_stale(root, cfg, con)
    finally:
        con.close()

    shared = connect_shared_ro(root)
    try:
        leases = ([(r["path"], r["holder"]) for r in shared.execute(
            "SELECT path, holder FROM lease WHERE until > ?",
            (time.time(),)).fetchall()] if shared else [])
    except sqlite3.OperationalError:
        leases = []
    finally:
        if shared:
            shared.close()
    out += ["", "## 写入租约（进行中）",
            *([f"- {p}：{o}" for p, o in leases] or ["（无）"])]
    out += ["", f"## 待复核章节：{len(stale)} 个"]

    if task:
        hits = search.search(root, cfg, task, k=k)
        lines = [f"- {h['path']} {h['anchor']} {' '.join(h['flags'])}\n  {h['snippet']}"
                 for h in hits]
        out += ["", f"## 与当前任务相关（{task}）", *(lines or ["（无）"])]
    return "\n".join(out)
