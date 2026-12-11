"""knowledge：逐节对证（防线二）。
状态的权威来源（全部已提交，或可由 git 重算）：
- 章节头注释：id、deps、verified_at
- .mem/deps.json：依赖基线（HEAD 中的 blob sha）
- .mem/flags.json：举旗
待复核 = 依赖未对证 / 依赖内容与基线不同 / 依赖不存在 / 已过期 / 有未关闭举旗。
"""
import json
import re
import subprocess
from pathlib import Path

from . import core

DOC_ZONES = ("knowledge", "skills")
DEPS_REL = ".mem/deps.json"
FLAGS_REL = ".mem/flags.json"
JOURNAL_REL = ".mem/journal.log"
DECISIONS = ("keep", "rewrite", "delete")
REVIEWERS = ("curator", "human")
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
HEADER_RE = re.compile(r"^<!--\s*mem:section\s+(.*?)\s*-->\s*$")
HDR_RE = re.compile(r"^<!--\s*mem:section\s+(.*?)\s*-->$")
HEADING_RE = re.compile(r"^##\s+\S")
ATTR_RE = re.compile(r"([A-Za-z_]+)=(\S+)")
CODE_REF_RE = re.compile(r"`([^`\s]+\.[A-Za-z0-9]+)`")


# ---------- git 与路径 ----------

def _git(root, *args):
    r = subprocess.run(["git", *args], cwd=str(root), capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    return r.stdout if r.returncode == 0 else None


def _head_blob(root, path):
    out = _git(root, "rev-parse", "-q", "--verify", f"HEAD:{path}")
    return out.strip() if out and out.strip() else None


def _last_commit(root, path):
    out = _git(root, "log", "-1", "--format=%h", "--", path)
    return out.strip() if out and out.strip() else None


def _last_commit_date(root, path):
    out = _git(root, "log", "-1", "--format=%cs", "--", path)
    return out.strip() if out and out.strip() else ""


def _rel(root, p):
    p = Path(p)
    if not p.is_absolute():
        p = Path(root) / p
    return p.resolve().relative_to(Path(root).resolve()).as_posix()


# ---------- 章节解析 ----------

def doc_files(root):
    root = Path(root)
    for z in DOC_ZONES:
        d = root / z
        if d.is_dir():
            yield from sorted(d.rglob("*.md"))


def sections(text):
    """逐节解析，返回 (lines, secs)。每节键固定为：
    id, title, heading, attrs, deps, verified_at, start, end, hdr。
    start：'## ' 标题行下标；end：下一个 '# ' 或 '## ' 行下标（不含）；
    hdr：紧邻标题上方的 mem:section 头注释下标，没有则为 None。"""
    lines = text.split("\n")
    bounds = [i for i, ln in enumerate(lines) if ln.startswith(("# ", "## "))]
    secs = []
    for n, start in enumerate(bounds):
        if not lines[start].startswith("## "):
            continue
        end = bounds[n + 1] if n + 1 < len(bounds) else len(lines)
        hdr, attrs = None, {}
        if start > 0:
            m = HDR_RE.match(lines[start - 1].strip())
            if m:
                hdr = start - 1
                attrs = dict(ATTR_RE.findall(m.group(1)))
        secs.append({
            "id": attrs.get("id") or None,
            "title": lines[start][3:].strip(),
            "heading": lines[start],
            "attrs": attrs,
            "deps": [d for d in attrs.get("deps", "").split(",") if d],
            "verified_at": attrs.get("verified_at") or None,
            "start": start,
            "end": end,
            "hdr": hdr,
        })
    return lines, secs


def _header(sid, deps, verified_at):
    return f"<!-- mem:section id={sid} deps={','.join(deps)} verified_at={verified_at} -->"


def iter_sections(root):
    for p in doc_files(root):
        _, secs = sections(p.read_text(encoding="utf-8"))
        for s in secs:
            yield _rel(root, p), s


def _locate(root, sid):
    for p in doc_files(root):
        lines, secs = sections(p.read_text(encoding="utf-8"))
        for s in secs:
            if s["id"] == sid:
                return p, lines, s
    return None


def find_section(root, sid):
    return _locate(root, sid)


# ---------- 状态文件 ----------

def load_deps(root):
    p = Path(root) / DEPS_REL
    if not p.exists():
        return {"version": 1, "sections": {}}
    return json.loads(p.read_text(encoding="utf-8"))


def save_deps(root, data):
    core.atomic_write(Path(root) / DEPS_REL,
                      json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def load_flags(root):
    p = Path(root) / FLAGS_REL
    if not p.exists():
        return []
    return json.loads(p.read_text(encoding="utf-8")).get("flags", [])


def _save_flags(root, flags):
    core.atomic_write(Path(root) / FLAGS_REL,
                      json.dumps({"flags": flags}, ensure_ascii=False, indent=2) + "\n")


def _journal(root, record):
    p = Path(root) / JOURNAL_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": core.today(), **record}, ensure_ascii=False) + "\n")


# ---------- 标注与对证 ----------

def annotate(root, target, code_root="."):
    """为章节写入头注释。deps 由正文中反引号引用且存在于 code_root 下的文件推断，并与已有 deps 合并。
    verified_at 缺省取文件最近提交日期；未提交则留空（视为未核实，亮红）。"""
    root = Path(root)
    rel = _rel(root, target)
    p = root / rel
    lines, secs = sections(p.read_text(encoding="utf-8"))
    touched = []
    for s in reversed(secs):   # 从后往前改，避免行号错位
        body = "\n".join(lines[s["start"]:s["end"]])
        refs = []
        for ref in CODE_REF_RE.findall(body):
            cand = Path(code_root) / ref
            if (root / cand).is_file():
                refs.append(cand.as_posix())
        deps = sorted(set(s["deps"]) | set(refs))
        sid = s["id"] or "sec_" + core.ulid().lower()
        verified = s["verified_at"] or _last_commit_date(root, rel)
        header = _header(sid, deps, verified)
        if s["hdr"] is not None:
            lines[s["hdr"]] = header
        else:
            lines.insert(s["start"], header)
        touched.append(sid)
    core.atomic_write(p, "\n".join(lines))
    return list(reversed(touched))


def stamp(root, con=None, against="HEAD"):
    """为依赖补记 HEAD 基线。只补缺失，不覆盖已有基线，因此不会清除待复核（决定 4）。返回新增基线数。
    against 参数保留以兼容旧调用，当前只支持 HEAD。"""
    root = Path(root)
    deps = load_deps(root)
    live, added = set(), 0
    for rel, s in iter_sections(root):
        if not s["id"]:
            continue
        live.add(s["id"])
        entry = deps["sections"].setdefault(s["id"], {"file": rel, "deps": {}})
        entry["file"] = rel
        for d in s["deps"]:
            if d not in entry["deps"]:
                entry["deps"][d] = _head_blob(root, d)
                added += 1
    for sid in list(deps["sections"]):
        if sid not in live:
            del deps["sections"][sid]
    save_deps(root, deps)
    return added


def mark_changed(root, con, base, head="HEAD"):
    """已废弃：待复核状态现算（见 current_stale），无需打标。保留空实现以兼容旧调用。"""
    return []


def current_stale(root, cfg, con=None):
    """现算待复核项，返回 [{section, path, reason, evidence}]。
    reason 取值：unstamped | dep_missing | code_changed | expired | flag。
    不读写数据库，全新克隆结果与本地一致。"""
    root = Path(root)
    deps = load_deps(root)
    ttl = int(cfg.get("knowledge", {}).get("section_ttl_days", 90))
    open_flags = {}
    for f in load_flags(root):
        if f.get("status") == "open":
            open_flags.setdefault(f["section"], []).append(f)
    out = []
    for rel, s in iter_sections(root):
        sid = s["id"]
        if not sid:
            continue   # 无标识章节由巡检单独报告
        base = deps["sections"].get(sid, {}).get("deps", {})
        found = []
        for d in s["deps"]:
            if d not in base:
                found.append(("unstamped", f"依赖 {d} 尚未对证，运行 memctl knowledge stamp"))
                continue
            cur = _head_blob(root, d)
            if cur is None:
                found.append(("dep_missing", f"{d} 不存在于 HEAD"))
            elif cur != base[d]:
                found.append(("code_changed", f"{d}@{_last_commit(root, d) or '?'}"))
        if not s["verified_at"]:
            found.append(("expired", "未核实（verified_at 为空）"))
        else:
            try:
                if core.age_days(s["verified_at"]) > ttl:
                    found.append(("expired", f"verified_at={s['verified_at']}，超过 {ttl} 天"))
            except core.MemError:
                found.append(("expired", f"verified_at 格式非法：{s['verified_at']}"))
        for f in open_flags.get(sid, []):
            found.append(("flag", f"举旗 {f['id']}：{f['evidence'][:60]}"))
        for reason, evidence in found:
            out.append({"section": sid, "path": rel, "reason": reason, "evidence": evidence})
    return out


def stale_section_ids(root, cfg, con=None):
    """待复核章节数（去重）。门禁与 --count 使用它。"""
    return sorted({x["section"] for x in current_stale(root, cfg)})


# ---------- 复核与举旗 ----------

def _close_flags(root, sid, decision, today):
    flags = load_flags(root)
    changed = False
    for f in flags:
        if f.get("section") == sid and f.get("status") == "open":
            f["status"] = f"closed:{decision}"
            f["closed_at"] = today
            changed = True
    if changed:
        _save_flags(root, flags)


def review(root, con, sid, decision, *, role, by, new_text=None):
    """复核章节。只允许 curator 或 human。
    keep：更新 verified_at 为今天，基线更新为 HEAD。
    rewrite：用 new_text 替换章节正文，基线更新为 HEAD。
    delete：删除整节，删除基线。
    返回后由 curator 或 human 执行 git add 与 commit（章节文件与 deps.json 一并提交）。"""
    root = Path(root)
    if role not in REVIEWERS:
        raise core.MemError(
            "forbidden", "只有 curator 或 human 可以复核章节（agent 只能举旗）",
            route={"correct_home": "memctl flag add", "action": "flag",
                   "retry_hint": f'memctl flag add --section {sid} --evidence "<不少于10字的证据>" --by <你>'})
    if decision not in DECISIONS:
        raise core.MemError("bad_decision", f"decision 必须是 {'|'.join(DECISIONS)}")
    found = _locate(root, sid)
    if not found:
        raise core.MemError(
            "no_section", f"找不到章节 {sid}",
            route={"correct_home": "knowledge/ 或 skills/ 下的文件", "action": "annotate",
                   "retry_hint": "memctl knowledge annotate <文件> --code-root <dir>"})
    p, lines, s = found
    rel = _rel(root, p)
    today = core.today()
    if decision == "delete":
        new_lines = lines[:s["hdr"]] + lines[s["end"]:]
    else:
        if decision == "keep":
            body = lines[s["start"]:s["end"]]
        else:
            if not new_text or not HEADING_RE.match(new_text.lstrip()):
                raise core.MemError("bad_rewrite", "rewrite 需要 --file 提供以 ## 开头的新章节内容")
            body = [l for l in new_text.strip("\n").split("\n") if not HEADER_RE.match(l)]
        new_lines = lines[:s["hdr"]] + [_header(sid, s["deps"], today)] + body + lines[s["end"]:]
    core.atomic_write(p, "\n".join(new_lines))
    deps = load_deps(root)
    if decision == "delete":
        deps["sections"].pop(sid, None)
    else:
        deps["sections"][sid] = {"file": rel,
                                 "deps": {d: _head_blob(root, d) for d in s["deps"]}}
    save_deps(root, deps)
    _close_flags(root, sid, decision, today)
    _journal(root, {"op": "review", "section": sid, "decision": decision, "by": by, "file": rel})
    return {"section": sid, "decision": decision, "file": rel,
            "file_changed": True, "deps_changed": True,
            "next": "由 curator 或 human 执行 git add 与 git commit（章节文件与 deps.json 一并提交）"}


def flag_add(root, con, section, evidence, by):
    """举旗：立即让章节进入待复核（直到 review 关闭）。证据不少于 10 字。"""
    ev = (evidence or "").strip()
    if len(ev) < 10:
        raise core.MemError(
            "weak_evidence", "举旗证据不少于 10 字，并写明具体位置",
            route={"correct_home": "举旗证据", "action": "flag_again",
                   "retry_hint": "补充：哪个文件、哪句话、与什么事实冲突"})
    if not _locate(root, section):
        raise core.MemError(
            "no_section", f"找不到章节 {section}",
            route={"correct_home": "knowledge/ 或 skills/ 下的文件", "action": "annotate",
                   "retry_hint": "memctl knowledge annotate <文件> --code-root <dir>"})
    flags = load_flags(root)
    f = {"id": "flag_" + core.ulid().lower(), "section": section, "evidence": ev,
         "by": by, "status": "open", "created_at": core.today(), "closed_at": None}
    flags.append(f)
    _save_flags(root, flags)
    _journal(root, {"op": "flag", "section": section, "by": by})
    return f
