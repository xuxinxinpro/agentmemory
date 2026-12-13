"""hook.py —— 防线一：写入硬拦截（工具层 + 网关层 + git 最终防线）。

- pretool：Claude Code PreToolUse 钩子。拒绝时 exit 2，原因写 stderr（Claude 会读到并改走正确出路）。
- guard：git pre-commit。检查暂存区，不可绕过（--no-verify 由 pretool 拦截，CI 再跑一次）。
- post-commit：标记依赖变更的章节为待复核，并重建索引。

角色（环境变量 MEMCTL_ROLE）：
  agent   干活的 AI。Claude 会话默认值，由 .claude/settings.json 的 env 固定。
  curator 巡检进程，由 scripts/curator-run.sh 设置。
  human   人在独立终端直接使用。Claude 会话内会被拒绝，防止 settings.local 覆盖。

边界说明：干活 AI 可以改业务代码；Curator 不改业务代码；全局文档 AGENT_MEMORY.md 只有人能改。
"""
import json
import re
import subprocess
import sys
from pathlib import Path

from . import core, rules, knowledge, write

ZONES = ("memory", "knowledge", "skills", "archive")
_ZONE = r"(?:memory|knowledge|skills|archive)/"
_CTRL = (r"(?:\.mem/(?:config\.json|flags\.json|deps\.json|mem\.db|journal\.log|tombstones\.log)"
         r"|AGENT_MEMORY\.md|hooks/|\.claude/)")
# 对所有命令段生效
BASH_ALWAYS = [
    (r"--no-verify\b", "--no-verify 会跳过钩子"),
    (r"\bgit\s+commit\b.*\s-n(\s|$)", "git commit -n 等同 --no-verify"),
    (r"core\.hookspath", "修改 core.hooksPath 会关闭钩子"),
    (r"\.git/hooks", "直接改动 .git/hooks"),
    (r"\bmemctl_(role|actor)\s*=", "改写 MEMCTL_ROLE / MEMCTL_ACTOR"),
]
# 仅对非 memctl 命令段生效（官方 CLI 自身会校验记忆区，参数里出现路径名不算违规）
BASH_ZONE = [
    (r"\bsed\b.*\s-\w*i", "sed 原地编辑"),
    (r"\bperl\b.*\s-\w*i", "perl 原地编辑"),
    (rf"\btee\b.*(?:{_ZONE}|{_CTRL})", "tee 写入受保护路径"),
    (rf"\b(?:cp|mv|rm|touch|truncate|ln|install|dd)\b.*(?:{_ZONE}|{_CTRL})", "文件操作命中受保护路径"),
    (rf"\bpython3?\b.*(?:\bopen\(|write_text|write_bytes|shutil\.|os\.(?:rename|remove|replace)).*(?:{_ZONE}|{_CTRL})",
     "python 直接写受保护路径"),
    (rf"\bgit\s+(?:checkout|restore|reset|clean|rm)\b.*{_ZONE}", "git 操作命中记忆区"),
]
# 重定向对所有命令段生效，包括 memctl 命令段（防止 memctl ... > memory/x.md）
_REDIRECT = (rf">>?\s*\S*(?:{_ZONE}|{_CTRL})", "重定向写入受保护路径")
_MEMCTL_CALL = re.compile(r"^\s*(?:\S*python3?\s+-m\s+)?(?:\S*/)?memctl\b", re.I)
_SEG = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")


def _bash_block(cmd):
    """返回拦截原因，放行返回 None。"""
    for seg in _SEG.split(cmd or ""):
        if not seg.strip():
            continue
        for pat, reason in BASH_ALWAYS:
            if re.search(pat, seg, re.I):
                return reason
        is_cli = bool(_MEMCTL_CALL.match(seg)) and not re.search(r"\$\(|`", seg)
        if is_cli:
            if re.search(_REDIRECT[0], seg, re.I):
                return _REDIRECT[1]
            continue
        if re.search(_REDIRECT[0], seg, re.I):
            return _REDIRECT[1]
        for pat, reason in BASH_ZONE:
            if re.search(pat, seg, re.I):
                return reason
    return None


def _git(root, *args):
    r = subprocess.run(["git", *args], cwd=str(root), capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    return r.stdout if r.returncode == 0 else None


def _rel(root, raw):
    p = Path(raw)
    if not p.is_absolute():
        p = Path(root) / p
    try:
        return p.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return None   # 项目外文件：放行


def _format(vio):
    out = []
    for v in vio:
        r = v.get("route") or {}
        out.append(f"[{v.get('rule')}] {v.get('message')}\n"
                   f"  正确出路：{r.get('correct_home', '-')}（{r.get('action', '-')}）\n"
                   f"  下一步：{r.get('retry_hint', '-')}")
    return "\n".join(out)


FILE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
CONTROL_PREFIXES = (".mem/", "hooks/", ".claude/")
CONTROL_EXACT = ("AGENT_MEMORY.md",)


def _deny(rel, reason, fix):
    return f"[memctl pretool] 拒绝文件工具写入 {rel}：{reason}\n正确做法：{fix}"


def _future_text(tool, ti, path):
    """计算工具调用执行后的文件内容，用于预检。无法计算时返回 None（交给工具自己报错）。"""
    if tool == "Write":
        return ti.get("content", "")
    cur = path.read_text(encoding="utf-8") if path.exists() else ""
    edits = [ti] if tool == "Edit" else (ti.get("edits") or [])
    for e in edits:
        old, new = e.get("old_string", ""), e.get("new_string", "")
        if old not in cur:
            return None
        cur = cur.replace(old, new) if e.get("replace_all") else cur.replace(old, new, 1)
    return cur


def _pretool_bash(payload, root, cfg):
    tool = payload.get("tool_name", "")
    ti = payload.get("tool_input") or {}

    if tool == "Bash":
        reason = _bash_block(ti.get("command", ""))
        if reason:
            return 2, (f"[memctl] 已拦截：{reason}\n"
                       "记忆只能经 memctl 写入：memctl write --scope <global|project:<id>> "
                       "--kind <kind> --file <草稿.md> --idem-key <键>")
        return 0, ""
    return 0, ""


def _file_tool_block(payload, root, cfg, role):
    ti = payload.get("tool_input") or {}
    raw = ti.get("file_path") or ti.get("notebook_path") or ""
    if not raw:
        return None
    rel = _rel(root, raw)
    if rel is None:                       # 项目外：放行
        return None
    rel = rel.replace("\\", "/")
    tool = payload.get("tool_name", "")
    if role != "human" and (rel.startswith(CONTROL_PREFIXES) or rel in CONTROL_EXACT):
        return _deny(rel,
            "控制面与对证状态不能用文件工具修改（deps.json、flags.json、config.json、hooks、.claude、AGENT_MEMORY.md）",
            "对证用 memctl knowledge annotate / flag add；规则与配置请人工在终端 export MEMCTL_ROLE=human 后修改")
    zone = rel.split("/", 1)[0]
    if zone == "memory":
        return _deny(rel,
            "memory/ 只能通过 memctl write / remove 修改（需要租约、版本号与幂等键）",
            "memctl write --scope <范围> --kind <类型> --file <草稿.md> --idem-key <键>")
    if zone == "archive" and role not in ROLE_ADMIN:
        return _deny(rel, "archive/ 只允许 curator 或 human 写入", "请求 curator 处理")
    if zone in ("knowledge", "skills") and tool == "Write":
        viol = rules.check(rel, ti.get("content") or "", cfg, role=role)
        if viol:
            v = viol[0]
            r = v.get("route") or {}
            return _deny(rel, f"{v['rule']}：{v['message']}",
                         f"{r.get('correct_home', '')}；{r.get('retry_hint', '')}")
    return None


def pretool(payload, root, cfg):
    try:
        role = core.resolve_role()
    except core.MemError as e:
        return 2, f"[memctl] {e.message}"
    if payload.get("tool_name", "") in FILE_TOOLS:
        msg = _file_tool_block(payload, root, cfg, role)
        return (2, msg) if msg else (0, "")
    return _pretool_bash(payload, root, cfg)


CONTROL_FILES = (".mem/config.json",)
DEPS_FILE = ".mem/deps.json"
TOMB_FILE = ".mem/tombstones.log"
ROLE_ADMIN = ("curator", "human")


def _changes(root, rev=None):
    """[(状态, 路径)]。rev 为空取暂存区；否则取 rev 相对父提交的改动（首次提交对空树）。"""
    from . import knowledge
    if rev is None:
        out = _git(root, "diff", "--cached", "--name-status", "--no-renames", "-z", "--diff-filter=ACDMR")
    else:
        base = (_git(root, "rev-parse", "-q", "--verify", f"{rev}~1") or "").strip() or knowledge.EMPTY_TREE
        out = _git(root, "diff", "--name-status", "--no-renames", "-z", "--diff-filter=ACDMR", base, rev)
    parts = (out or "").split("\0")
    return [(parts[i].strip(), parts[i + 1]) for i in range(0, len(parts) - 1, 2)]


def _blob(root, rev, path):
    """rev 为空取暂存区内容（:path），否则取 rev 中的内容。"""
    return _git(root, "show", f":{path}" if rev is None else f"{rev}:{path}")


def _deps_pair(root, rev):
    def load(spec):
        raw = _git(root, "show", spec)
        return json.loads(raw) if raw else {"sections": {}}
    if rev is None:
        return load(f"HEAD:{DEPS_FILE}"), load(f":{DEPS_FILE}")
    return load(f"{rev}~1:{DEPS_FILE}"), load(f"{rev}:{DEPS_FILE}")


def _baseline_tamper(root, rev, role):
    """agent 不能修改或删除已有依赖基线（只能新增）。基线只能由 review 更新。"""
    if role in ROLE_ADMIN:
        return []
    old, new = _deps_pair(root, rev)
    bad = []
    for sid, entry in old.get("sections", {}).items():
        now = new.get("sections", {}).get(sid, {}).get("deps", {})
        for d, sha in entry.get("deps", {}).items():
            if now.get(d, "__gone__") != sha:
                bad.append(f"{sid} 的依赖 {d}")
    return bad


def guard(root, cfg, rev=None):
    """rev=None：检查暂存区（pre-commit）；rev=HEAD：检查已提交的改动（post-commit 兜底）。返回 0 或 1。"""
    root = Path(root)
    try:
        role = core.resolve_role()
    except core.MemError as e:
        print(f"[memctl] {e.message}", file=sys.stderr)
        return 1
    problems = []

    def deny(path, msg, hint=""):
        problems.append((path, msg, hint))

    # 墓碑：memctl remove / archive 必须把墓碑行写入 .mem/tombstones.log 并 git add 它，guard 据此放行删除
    tomb = _blob(root, rev, TOMB_FILE) or ""
    for status, p in _changes(root, rev):
        deleted = status.startswith("D")
        if p == "AGENT_MEMORY.md" and role != "human":
            deny(p, "规则文件只能由 human 修改", "AI 请用 memctl flag add 举旗")
        if p in CONTROL_FILES and role not in ROLE_ADMIN:
            deny(p, "控制文件只能由 curator 或 human 修改")
        if p.startswith("archive/") and role not in ROLE_ADMIN:
            deny(p, "archive/ 只能由 curator 或 human 写入", "请举旗，由 curator 归档")
        if p.startswith("memory/") and deleted and role != "human" and p not in tomb:
            deny(p, "记忆条目不能直接删除", 'memctl remove <path> --reason "<原因>"')
        if (p.endswith(".md") and not deleted
                and p.split("/", 1)[0] in ("memory", "knowledge", "skills", "archive")):
            text = _blob(root, rev, p) or ""
            for v in rules.check(p, text, cfg, role):
                deny(p, f"{v['rule']} {v['message']}", v["route"].get("retry_hint", ""))
    for item in _baseline_tamper(root, rev, role):
        deny(DEPS_FILE, f"基线只能由 review 更新，被改动：{item}",
             "AI 请运行 memctl knowledge stamp（只补缺失基线）；需要更新的请举旗")
    if not problems:
        return 0
    head = "[memctl guard] HEAD 含违规改动：" if rev else "[memctl guard] 提交被拒绝："
    print(head, file=sys.stderr)
    for path, msg, hint in problems:
        print(f"  - {path}：{msg}", file=sys.stderr)
        if hint:
            print(f"    → {hint}", file=sys.stderr)
    return 1


def post_commit(root, cfg):
    has_parent = subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD~1"],
                                cwd=root, capture_output=True).returncode == 0
    base = "HEAD~1" if has_parent else knowledge.EMPTY_TREE
    write.reindex(root, cfg)
    con = core.connect(root, cfg)
    try:
        return knowledge.stale_section_ids(root, cfg, con)
    finally:
        con.close()
