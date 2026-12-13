"""memctl 本地只读看板。

启动：.venv/bin/python -m memctl.webui
       .venv/bin/python -m memctl.webui --port 8766 --root /path/to/repo

只读：不写文件、不改索引、不执行会改变 git 状态的命令。
只监听 127.0.0.1，只接受 GET，并校验 Host 头（防 DNS 重绑定）。
只用标准库。
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sqlite3
import subprocess
import sys
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import core, knowledge
from .shared import connect_shared_ro

REFRESH = 30
TAIL = 40
TITLE = "memctl 看板"
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def E(x):
    return html.escape("" if x is None else str(x))


# ---------- 只读数据源 ----------

def _git(root, *args):
    try:
        r = subprocess.run(["git", "-C", str(root), *args],
                           capture_output=True, text=True, timeout=10)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _tail(path, n=TAIL):
    p = Path(path)
    if not p.is_file():
        return []
    return p.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]


def _safe(fn, *args):
    """单个面板失败只显示错误，不拖垮整页。返回 (值, 错误文本)。"""
    try:
        return fn(*args), None
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"


def _db(root, cfg):
    p = (Path(root) / cfg.get("db", ".mem/mem.db")).resolve()
    if not p.is_file():
        raise FileNotFoundError("索引库不存在，请运行 memctl reindex")
    con = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _leases(root, cfg):
    con = connect_shared_ro(root)
    if con is None:
        return []
    try:
        now = time.time()
        rows = con.execute(
            "SELECT path, holder, until FROM lease WHERE until > ?", (now,)).fetchall()
        return [{"path": r["path"], "owner": r["holder"],
                 "expires_in": round(r["until"] - now)} for r in rows]
    finally:
        con.close()


def _audit(root, cfg):
    con = _db(root, cfg)
    try:
        last = con.execute(
            "SELECT run_id, run_date FROM audit_run "
            "ORDER BY run_date DESC, run_id DESC LIMIT 1").fetchone()
        if last is None:
            return None
        rows = con.execute(
            "SELECT check_name, checked, total, failed, status FROM audit_run "
            "WHERE run_id = ? ORDER BY check_name", (last["run_id"],)).fetchall()
        return {"run_date": last["run_date"], "rows": [dict(r) for r in rows]}
    finally:
        con.close()


def _stale(root, cfg):
    return [dict(x) for x in knowledge.current_stale(root, cfg)]


def _flags(root):
    data = knowledge.load_flags(root)
    if isinstance(data, dict) and "flags" in data:
        data = data["flags"]
    items = data.values() if isinstance(data, dict) else (data or [])
    return [f for f in items if isinstance(f, dict) and f.get("status", "open") == "open"]


def _report_files(root):
    d = Path(root) / "reports"
    return sorted(d.glob("*.md"), reverse=True) if d.is_dir() else []


def _report_stats(text):
    items = bad = 0
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells and cells[-1] in ("PASS", "FAIL", "RED"):
            items += 1
            if cells[-1] != "PASS":
                bad += 1
    return {"items": items, "bad": bad}


def _cell(tag, text):
    m = re.search(r"\b(PASS|FAIL|RED)\b", text)
    cls = f' class="{m.group(1)}"' if m else ""
    return f"<{tag}{cls}>{E(text)}</{tag}>"


def _render_report(text):
    out, rows = [], []

    def flush():
        if not rows:
            return
        trs = []
        for i, cells in enumerate(rows):
            tag = "th" if i == 0 else "td"
            trs.append("<tr>" + "".join(_cell(tag, c) for c in cells) + "</tr>")
        out.append("<table>" + "".join(trs) + "</table>")
        rows.clear()

    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if all(c and set(c) <= set("-: ") for c in cells):
                continue
            rows.append(cells)
            continue
        flush()
        if line.startswith("#"):
            level = len(line) - len(line.lstrip("#"))
            tag = "h2" if level == 1 else "h3"
            out.append(f"<{tag}>{E(line.lstrip('#').strip())}</{tag}>")
        elif line:
            out.append(f"<p>{E(line)}</p>")
    flush()
    return "\n".join(out)


def _git_view(root):
    head = _git(root, "rev-parse", "--abbrev-ref", "HEAD").strip() or "（无提交）"
    dirty = [l for l in _git(root, "status", "--porcelain").splitlines() if l]
    commits = []
    for l in _git(root, "log", "-n", "15", "--date=iso",
                  "--format=%h%x09%an%x09%ad%x09%s").splitlines():
        p = l.split("\t", 3)
        if len(p) == 4:
            commits.append(p)
    rollbacks = sum("reset: moving to HEAD~1" in l for l in
                    _git(root, "reflog", "-n", "200", "--format=%gs").splitlines())
    hooks = _git(root, "config", "core.hooksPath").strip()
    return {"head": head, "dirty": dirty, "commits": commits,
            "rollbacks": rollbacks, "hooks": hooks}


def _role_warnings(root):
    files = [Path(root) / ".claude/settings.json",
             Path(root) / ".claude/settings.local.json",
             Path.home() / ".claude/settings.json"]
    warns = []
    for f in files:
        if not f.is_file():
            continue
        try:
            env = json.loads(f.read_text(encoding="utf-8")).get("env") or {}
            role = env.get("MEMCTL_ROLE")
        except (ValueError, OSError, AttributeError):
            warns.append(f"{f} 无法解析")
            continue
        if role not in (None, "agent"):
            warns.append(f"{f} 把 MEMCTL_ROLE 设为 {role}，该会话将不受 agent 限制")
    return warns


def _events(root):
    con = connect_shared_ro(root)
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT at, actor, path, decision, code, version FROM write_log "
            "ORDER BY seq DESC LIMIT ?", (TAIL,)).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()

    out = []
    for r in reversed(rows):
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["at"]))
        detail = r["code"] or (f"v{r['version']}" if r["version"] is not None else "")
        out.append([when, r["actor"], r["path"], r["decision"], detail])
    return out


def _todo(root):
    p = Path(root) / "TODO.md"
    if not p.is_file():
        return []
    return [l.strip()[5:].strip() for l in p.read_text(encoding="utf-8").splitlines()
            if l.strip().startswith("- [ ]")]


def collect(root, day=None):
    root = Path(root)
    cfg = core.load_config(root)
    errors = {}
    stale, errors["待复核章节"] = _safe(_stale, root, cfg)
    flags, errors["举旗"] = _safe(_flags, root)
    leases, errors["租约"] = _safe(_leases, root, cfg)
    audit, errors["巡检"] = _safe(_audit, root, cfg)

    files = _report_files(root)
    chosen = None
    if day and DAY_RE.fullmatch(day):
        chosen = next((f for f in files if f.stem == day), None)
    if chosen is None and files:
        chosen = files[0]
    report_text = chosen.read_text(encoding="utf-8") if chosen else ""
    rstats = _report_stats(report_text) if chosen else None

    git = _git_view(root)
    today = date.today().isoformat()
    summary = {
        "report_today": (root / "reports" / f"{today}.md").is_file(),
        "report_bad": rstats["bad"] if rstats else None,
        "stale": None if stale is None else len(stale),
        "flags": None if flags is None else len(flags),
        "leases": None if leases is None else len(leases),
        "hooks": bool(git["hooks"]),
        "rollbacks": git["rollbacks"],
    }
    return {
        "root": str(root),
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "summary": summary,
        "errors": {k: v for k, v in errors.items() if v},
        "role_warnings": _role_warnings(root),
        "stale": stale or [],
        "flags": flags or [],
        "leases": leases or [],
        "audit": audit,
        "git": git,
        "events": _events(root),
        "todo": _todo(root),
        "reports": [f.stem for f in files[:30]],
        "report_name": chosen.name if chosen else None,
        "report_text": report_text,
        "logs": {
            "curator": _tail(root / ".mem" / "curator.log"),
            "journal": _tail(root / ".mem" / "journal.log"),
            "tombstones": _tail(root / ".mem" / "tombstones.log"),
        },
    }


# ---------- 渲染 ----------

CSS = """
:root{
  --bg:#f4f6f8; --panel:#fff; --ink:#1c2128; --muted:#6b7280; --line:#e5e7eb;
  --accent:#1f6feb; --ok:#1a7f37; --warn:#b35900; --bad:#cf222e;
  --okbg:#e8f5ec; --warnbg:#fff4e5; --badbg:#ffebe9; --shadow:0 1px 2px rgba(16,24,40,.05);
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;color:var(--ink);background:var(--bg);
  font:14px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
.wrap{max-width:1180px;margin:0 auto;padding:0 24px}
header.top{background:linear-gradient(135deg,#111827 0%,#1f2937 60%,#243244 100%);
  color:#fff;padding:22px 0 20px;margin-bottom:22px}
header.top .wrap{display:flex;align-items:flex-end;justify-content:space-between;gap:20px;flex-wrap:wrap}
.brand h1{margin:0;font-size:22px;letter-spacing:.5px;font-weight:650}
.brand p{margin:6px 0 0;color:#cbd5e1;font-size:12.5px;word-break:break-all}
.tags{display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end}
.tag{display:inline-flex;align-items:center;gap:5px;border:1px solid rgba(255,255,255,.22);
  border-radius:999px;padding:3px 10px;font-size:12px;color:#e5e7eb;background:rgba(255,255,255,.06)}
.tag.live::before{content:"";width:6px;height:6px;border-radius:50%;background:#3fb950;
  box-shadow:0 0 0 3px rgba(63,185,80,.18)}
main{padding-bottom:56px}
.banner{display:flex;align-items:center;gap:10px;border:1px solid;border-radius:10px;
  padding:11px 16px;margin:0 0 16px;font-weight:550;box-shadow:var(--shadow)}
.banner.ok{background:var(--okbg);border-color:#b7e1c3;color:#14532d}
.banner.warn{background:var(--warnbg);border-color:#f3d19b;color:#7a3e00}
.banner.bad{background:var(--badbg);border-color:#ffb3ad;color:#8a1c1c}
.banner .dot{width:9px;height:9px;border-radius:50%;background:currentColor;flex:none}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(148px,1fr));gap:12px;margin-bottom:18px}
.card{background:var(--panel);border:1px solid var(--line);border-top:3px solid var(--line);
  border-radius:10px;padding:12px 14px 11px;box-shadow:var(--shadow)}
.card .label{font-size:12px;color:var(--muted);letter-spacing:.3px}
.card b{display:block;font-size:25px;line-height:1.25;margin:3px 0 2px;font-variant-numeric:tabular-nums}
.card .hint{font-size:11.5px;color:#9aa3af}
.card.ok{border-top-color:var(--ok)} .card.ok b{color:var(--ok)}
.card.warn{border-top-color:var(--warn)} .card.warn b{color:var(--warn)}
.card.bad{border-top-color:var(--bad)} .card.bad b{color:var(--bad)}
nav.jump{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 18px}
nav.jump a{font-size:12.5px;color:#374151;background:#fff;border:1px solid var(--line);
  border-radius:999px;padding:5px 12px;box-shadow:var(--shadow)}
nav.jump a:hover{border-color:#c7d2fe;color:var(--accent);text-decoration:none}
section.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;
  padding:18px 20px;margin:14px 0;box-shadow:var(--shadow);scroll-margin-top:16px}
section.panel h2{margin:0 0 12px;font-size:16px;display:flex;align-items:center;gap:9px}
section.panel h2 .count{font-size:11.5px;font-weight:500;color:var(--muted);
  background:#f3f4f6;border:1px solid var(--line);border-radius:999px;padding:1px 8px}
h3{font-size:13px;margin:16px 0 6px;color:#374151}
p{margin:7px 0}
.muted{color:var(--muted)}
table{border-collapse:collapse;width:100%;margin:8px 0;background:#fff;font-size:13px}
th,td{border-bottom:1px solid var(--line);padding:7px 10px;text-align:left;vertical-align:top}
th{background:#f8fafc;color:#4b5563;font-weight:600;font-size:12px;white-space:nowrap}
tbody tr:hover{background:#f9fafb}
td.PASS{color:var(--ok);font-weight:650}
td.FAIL,td.RED{color:var(--bad);font-weight:650}
.pill{display:inline-block;border-radius:999px;padding:1px 8px;font-size:11.5px;font-weight:600}
.pill.PASS{background:var(--okbg);color:var(--ok)}
.pill.FAIL,.pill.RED{background:var(--badbg);color:var(--bad)}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin:4px 0 10px}
.chips a{font-size:12px;border:1px solid var(--line);border-radius:999px;padding:2px 9px;background:#fafafa}
.chips a.cur{background:#eef2ff;border-color:#c7d2fe;color:#3730a3;font-weight:600}
pre{background:#0f172a;color:#e2e8f0;border:1px solid #1e293b;border-radius:8px;
  padding:10px 12px;white-space:pre-wrap;word-break:break-word;font-size:12px;
  line-height:1.55;max-height:340px;overflow:auto;margin:6px 0}
pre.light{background:#f8fafc;color:#334155;border-color:var(--line)}
.err{background:var(--badbg);border:1px solid #ffb3ad;color:#8a1c1c;border-radius:8px;
  padding:8px 12px;margin:6px 0;font-size:13px}
.empty{color:#9aa3af;font-size:13px;margin:6px 0}
ul.todo{margin:6px 0;padding-left:20px}
ul.todo li{margin:3px 0}
details.log{border:1px solid var(--line);border-radius:8px;margin:8px 0;background:#fcfcfd}
details.log summary{cursor:pointer;padding:8px 12px;font-size:12.5px;color:#374151;font-weight:550}
details.log[open] summary{border-bottom:1px solid var(--line)}
details.log pre{border:0;border-radius:0 0 8px 8px;margin:0;max-height:300px}
footer{color:#9aa3af;font-size:11.5px;text-align:center;padding:26px 0 8px}
@media (max-width:640px){
  .wrap{padding:0 14px}
  header.top .wrap{align-items:flex-start}
  .cards{grid-template-columns:repeat(2,1fr)}
  section.panel{padding:14px}
  th,td{padding:6px 7px}
}
"""


def _table(headers, rows, empty="（无）"):
    if not rows:
        return f'<p class="empty">{E(empty)}</p>'
    head = "".join(f"<th>{E(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{E(c)}</td>" for c in r) + "</tr>" for r in rows)
    return (f"<table><thead><tr>{head}</tr></thead>"
            f"<tbody>{body}</tbody></table>")


def _audit_html(a):
    if not a:
        return '<p class="empty">尚无巡检记录，运行 memctl audit full</p>'
    bad = sum(1 for r in a["rows"] if r["status"] != "PASS")
    trs = "".join(
        f"<tr><td>{E(r['check_name'])}</td><td>{E(r['checked'])}</td>"
        f"<td>{E(r['total'])}</td><td>{E(r['failed'])}</td>"
        f"<td><span class='pill {E(r['status'])}'>{E(r['status'])}</span></td></tr>"
        for r in a["rows"])
    return (f"<p class='muted'>巡检日期 {E(a['run_date'])} · {len(a['rows'])} 项检查 · "
            f"{bad} 项未通过</p>"
            "<table><thead><tr><th>检查项</th><th>已查</th><th>总数</th><th>失败</th>"
            f"<th>状态</th></tr></thead><tbody>{trs}</tbody></table>")


def render(d):
    s, g, logs = d["summary"], d["git"], d["logs"]

    def card(label, value, cls="", hint=""):
        return (f'<div class="card {cls}"><div class="label">{E(label)}</div>'
                f"<b>{E(value)}</b><div class='hint'>{E(hint)}</div></div>")

    def num(v):
        return "—" if v is None else v

    stale_n = s["stale"] or 0
    flag_n = s["flags"] or 0
    err_n = len(d["errors"]) + len(d["role_warnings"])
    bad_n = s["report_bad"] or 0
    missing_report = 0 if s["report_today"] else 1
    missing_hooks = 0 if s["hooks"] else 1
    issues = stale_n + flag_n + err_n + bad_n + missing_report + missing_hooks

    if issues == 0:
        banner_cls, banner_text = "ok", "运行正常：待复核、举旗、日报异常、错误均为 0"
    elif err_n or stale_n or bad_n:
        banner_cls, banner_text = "bad", f"有 {issues} 项需要关注，先看下方的红色提示"
    else:
        banner_cls, banner_text = "warn", f"有 {issues} 项需要关注，见下方各面板"

    cards = "".join([
        card("待复核章节", num(s["stale"]), "bad" if stale_n else "ok", "知识章节需人复核"),
        card("未关闭举旗", num(s["flags"]), "warn" if flag_n else "ok", "知识章节的未决问题"),
        card("活动租约", num(s["leases"]), "warn" if s["leases"] else "ok", "正在被写入的文件"),
        card("今日日报", "已生成" if s["report_today"] else "未生成",
             "ok" if s["report_today"] else "warn", "reports/ 下当天文件"),
        card("日报异常项", num(s["report_bad"]), "bad" if bad_n else "ok", "最近一份巡检日报"),
        card("git 钩子", "已启用" if s["hooks"] else "未启用",
             "ok" if s["hooks"] else "bad", g["hooks"] or "core.hooksPath 未设置"),
        card("疑似撤销次数", s["rollbacks"], "warn" if s["rollbacks"] else "ok", "reflog 中的 reset"),
    ])
    notes = [f'<div class="err">{E(k)}：{E(v)}</div>' for k, v in d["errors"].items()]
    notes += [f'<div class="err">角色风险：{E(w)}</div>' for w in d["role_warnings"]]
    notes_html = "".join(notes)

    cur_stem = Path(d["report_name"]).stem if d["report_name"] else ""
    links = " ".join(
        f'<a class="{"cur" if x == cur_stem else ""}" href="/?report={E(x)}">{E(x)}</a>'
        for x in d["reports"]) or '<span class="empty">（无）</span>'
    report_html = (_render_report(d["report_text"])
                   or '<p class="empty">（无日报，运行 memctl audit full）</p>')
    stale_rows = [[x.get("section"), x.get("path"), x.get("reason"), x.get("evidence")]
                  for x in d["stale"]]
    flag_rows = [[f.get("id"), f.get("section"), f.get("by"), f.get("evidence")]
                 for f in d["flags"]]
    lease_rows = [[l["path"], l["owner"], f"{l['expires_in']} 秒"] for l in d["leases"]]
    todo_html = "".join(f"<li>{E(t)}</li>" for t in d["todo"]) or '<li class="empty">（无）</li>'
    dirty_txt = "\n".join(g["dirty"]) or "（工作区干净）"
    cur_txt = "\n".join(logs["curator"]) or "（无）"
    jr_txt = "\n".join(logs["journal"]) or "（无）"
    tb_txt = "\n".join(logs["tombstones"]) or "（无）"

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="{REFRESH}">
<link rel="icon" href="data:,">
<title>{TITLE}</title><style>{CSS}</style></head><body>
<header class="top"><div class="wrap">
  <div class="brand">
    <h1>{TITLE}</h1>
    <p>仓库 {E(d['root'])} · 生成于 {E(d['generated_at'])}</p>
  </div>
  <div class="tags">
    <span class="tag live">每 {REFRESH} 秒自动刷新</span>
    <span class="tag">只读 · 127.0.0.1</span>
  </div>
</div></header>
<main class="wrap">
  <div class="banner {banner_cls}"><span class="dot"></span>{E(banner_text)}</div>
  {notes_html}
  <div class="cards">{cards}</div>
  <nav class="jump">
    <a href="#report">日报</a><a href="#audit">巡检</a><a href="#stale">待复核</a>
    <a href="#flags">举旗</a><a href="#leases">租约</a><a href="#commits">提交</a>
    <a href="#dirty">未提交</a><a href="#events">agent 动作</a><a href="#todo">TODO</a>
    <a href="#logs">日志</a>
  </nav>

  <section class="panel" id="report">
    <h2>日报 <span class="count">{len(d['reports'])} 份</span></h2>
    <div class="chips">{links}</div>
    <p class="muted">当前显示：{E(d['report_name'] or '（无）')}</p>
    {report_html}
  </section>

  <section class="panel" id="audit">
    <h2>巡检 <span class="count">索引库最近一次</span></h2>
    {_audit_html(d['audit'])}
  </section>

  <section class="panel" id="stale">
    <h2>待复核章节 <span class="count">{stale_n}</span></h2>
    {_table(['章节', '文件', '原因', '证据'], stale_rows, '没有待复核章节')}
  </section>

  <section class="panel" id="flags">
    <h2>未关闭举旗 <span class="count">{flag_n}</span></h2>
    {_table(['举旗 id', '章节', '举旗人', '证据'], flag_rows, '没有未关闭的举旗')}
  </section>

  <section class="panel" id="leases">
    <h2>活动租约 <span class="count">{len(d['leases'])}</span></h2>
    {_table(['文件', '持有者', '剩余'], lease_rows, '当前没有活动租约')}
  </section>

  <section class="panel" id="commits">
    <h2>提交记录 <span class="count">最近 15 条</span></h2>
    <p class="muted">分支 {E(g['head'])} · 疑似撤销 {g['rollbacks']} 次（reflog 中 reset 到 HEAD~1）</p>
    {_table(['哈希', '作者', '时间', '说明'], g['commits'], '还没有提交')}
  </section>

  <section class="panel" id="dirty">
    <h2>未提交改动 <span class="count">{len(g['dirty'])}</span></h2>
    <pre class="light">{E(dirty_txt)}</pre>
  </section>

  <section class="panel" id="events">
    <h2>agent 动作 <span class="count">shared.write_log</span></h2>
    {_table(['时间', '操作者', '文件', '决定', '代码/版本'], d['events'],
            '暂无写入记录；由 write/remove/archive 产生')}
  </section>

  <section class="panel" id="todo">
    <h2>未完成任务 <span class="count">TODO.md</span></h2>
    <ul class="todo">{todo_html}</ul>
  </section>

  <section class="panel" id="logs">
    <h2>日志 <span class="count">最近 {TAIL} 行</span></h2>
    <details class="log" open><summary>巡检 .mem/curator.log</summary><pre>{E(cur_txt)}</pre></details>
    <details class="log"><summary>复核与举旗 .mem/journal.log</summary><pre>{E(jr_txt)}</pre></details>
    <details class="log"><summary>删除与归档 .mem/tombstones.log</summary><pre>{E(tb_txt)}</pre></details>
  </section>

  <footer>memctl v1.0 · 只读看板 · 数据来自本机仓库与索引库 · 不写任何文件</footer>
</main>
</body></html>"""


# ---------- HTTP ----------

class _Handler(BaseHTTPRequestHandler):
    server_version = "memctl-webui/1.0"

    def log_message(self, fmt, *args):
        return

    def _send(self, code, ctype, text):
        data = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self):
        port = self.server.server_port
        return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, "text/plain; charset=utf-8", "forbidden")
        url = urlparse(self.path)
        try:
            if url.path == "/":
                day = parse_qs(url.query).get("report", [None])[0]
                return self._send(200, "text/html; charset=utf-8",
                                  render(collect(self.server.root, day)))
            if url.path == "/api/status":
                body = json.dumps(collect(self.server.root), ensure_ascii=False,
                                  indent=2, default=str)
                return self._send(200, "application/json; charset=utf-8", body)
        except Exception as e:  # noqa: BLE001
            return self._send(500, "text/plain; charset=utf-8",
                              f"看板内部错误：{type(e).__name__}: {e}")
        return self._send(404, "text/plain; charset=utf-8", "not found")

    def do_POST(self):
        self._send(405, "text/plain; charset=utf-8", "只读看板，不接受写操作")

    do_PUT = do_PATCH = do_DELETE = do_POST


def main(argv=None):
    ap = argparse.ArgumentParser(prog="memctl.webui", description="memctl 只读本地看板")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--root", default=None, help="仓库根目录，默认从当前目录向上查找")
    a = ap.parse_args(argv)
    root = Path(core.find_root(Path(a.root).resolve() if a.root else None)).resolve()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), _Handler)
    srv.root = root
    print(f"memctl 看板：http://127.0.0.1:{a.port}/  （只读，Ctrl+C 退出）", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
