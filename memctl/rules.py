"""写入规则 R1–R8。每条规则都带 route（有去处才拒绝）。规则表见 README.md 的规则说明一节。"""
from __future__ import annotations

import functools
import json
import re

from . import core
from .core import parse_doc, to_int

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SCOPE_RE = re.compile(r"^(global|project:[A-Za-z0-9_\-]+)$")
MEMORY_FIELDS = ("id", "scope", "kind", "ttl_days", "verified_at")

# 状态词读 guard.status_words；以下模式统一从 guard 读取，缺项时用这里的默认值
DEFAULTS = {
    "placeholder_patterns": ["已迁移至", "搬至", r"见\s*\S+\.md", "内容已移走"],
    "placeholder_min_chars": 80,
    "update_section_pattern": r"^#+\s*(?:更新|补充|修订|Update)[^\n]*\d{4}-\d{2}-\d{2}",
    "update_marker": "以此为准",
    "live_keywords": ["今日", "当前", "截至", "实时"],
    "live_units": ["%", "元", "单", "个", "条", "万", "亿", "次", "ms", "秒"],
}


@functools.lru_cache(maxsize=16)
def _compile(key):
    g = json.loads(key)
    return {
        "placeholder": re.compile("|".join(g["placeholder_patterns"])),
        "placeholder_min_chars": int(g["placeholder_min_chars"]),
        "update": re.compile(f"(?m){g['update_section_pattern']}|{re.escape(g['update_marker'])}"),
        "live": re.compile("(?:" + "|".join(g["live_keywords"]) + r")[^\n]{0,20}?\d+(?:\.\d+)?\s*(?:"
                           + "|".join(re.escape(u) for u in g["live_units"]) + ")"),
    }


def _patterns(cfg):
    g = cfg.get("guard", {})
    merged = {k: g.get(k, v) for k, v in DEFAULTS.items()}
    return _compile(json.dumps(merged, sort_keys=True, ensure_ascii=False))

ROUTES = {
    "R1": {
        "correct_home": "memory/、knowledge/、skills/ 三区之一（archive/ 仅 curator 可写）",
        "action": "move",
        "retry_hint": "memctl write --scope <global|project:<id>> --kind <preference|policy|pointer|fact> --file <草稿.md> --idem-key <键>",
    },
    "R2": {
        "correct_home": "TODO.md（01 状态家）",
        "action": "relocate",
        "retry_hint": "删去状态描述，进度写入 TODO.md；记忆里只留稳定的事实或偏好",
    },
    "R3": {
        "correct_home": "knowledge/（长文档放知识库，memory/ 只留指针）",
        "action": "split",
        "retry_hint": "长内容放 knowledge/ 章节，memory/ 条目只写指针（路径 + 锚点）；单条不超过 4000 字节（约 1300 个中文字）",
    },
    "R4": {
        "correct_home": "原条目正文",
        "action": "rewrite",
        "retry_hint": "直接改写原句，删去「更新」「以此为准」等补丁；历史由 git 留底",
    },
    "R5": {
        "correct_home": "无，占位纸条直接删除",
        "action": "delete",
        "retry_hint": 'memctl remove <path> --reason "占位纸条"',
    },
    "R6": {
        "correct_home": "任务看板或原始来源（先核实）",
        "action": "reverify",
        "retry_hint": '核实后把 verified_at 改为今天（YYYY-MM-DD）再提交；若已不成立，用 memctl remove <path> --reason "<原因>" 删除',
    },
    "R7": {
        "correct_home": "业务系统（02 实时数据家）",
        "action": "rewrite_as_pointer",
        "retry_hint": "只写查法（去哪查、怎么查），不抄数字",
    },
    "R8": {
        "correct_home": "按字段表补齐 id、scope、kind、ttl_days、verified_at",
        "action": "fill_fields",
        "retry_hint": "ttl_days 只能取 30、90、180，且不超过该 kind 的上限；kind 与 scope 按枚举填写",
    },
}


def _v(rule, message):
    return {"rule": rule, "message": message, "route": dict(ROUTES[rule])}


def check_path(rel, cfg, role="agent"):
    roots = cfg["roots"]
    parts = rel.split("/")
    if rel.startswith("/") or ".." in parts or not rel.endswith(".md") or parts[0] not in roots.values():
        return [_v("R1", f"路径 {rel!r} 不在记忆区（memory/knowledge/skills/archive）内，或不是 .md 文件。")]
    if parts[0] == roots["archive"] and role != "curator":
        return [_v("R1", "archive/ 只能由 Curator 写入。")]
    return []


def _memory_rules(text, fm, cfg):
    g = cfg["guard"]
    ttl_map = g["ttl_days"]
    out = []
    va = fm.get("verified_at", "")
    if not DATE_RE.match(va or ""):
        out.append(_v("R6", f"verified_at 缺失或非 YYYY-MM-DD（当前值：{va or '空'}）。"))
    rest = [k for k in MEMORY_FIELDS if k != "verified_at" and not fm.get(k)]
    if rest:
        out.append(_v("R8", f"frontmatter 缺少必填字段：{', '.join(rest)}。"))
    kind = fm.get("kind")
    if kind and kind not in ttl_map:
        out.append(_v("R8", f"kind 取值非法：{kind}。可选：{', '.join(ttl_map)}。"))
    if fm.get("scope") and not SCOPE_RE.match(fm["scope"]):
        out.append(_v("R8", f"scope 格式非法：{fm['scope']}（应为 global 或 project:<id>）。"))
    if kind in ttl_map:
        ttl = to_int(fm.get("ttl_days"))
        if ttl is not None and (ttl not in (30, 90, 180) or ttl > ttl_map[kind]):
            out.append(_v("R8", f"ttl_days={ttl} 不合法：{kind} 上限为 {ttl_map[kind]} 天，且只能取 30/90/180。"))
    n = len(text.encode("utf-8"))
    if n > g["max_bytes"]:
        out.append(_v("R3", f"单条记忆 {n} 字节，超过上限 {g['max_bytes']} 字节（UTF-8 中文约 1300 字）。"))
    return out


def check(rel, text, cfg, role="agent"):
    """对一次写入（目标路径 + 完整新内容）执行规则，返回违规列表；空列表表示放行。"""
    viol = check_path(rel, cfg, role)
    if viol:
        return viol
    roots, guard = cfg["roots"], cfg["guard"]
    zone = rel.split("/")[0]
    if zone == roots["archive"]:
        return []
    pat = _patterns(cfg)
    fm, body = parse_doc(text)
    out = []
    if zone == roots["memory"]:
        out += _memory_rules(text, fm, cfg)
        kind = fm.get("kind", "")
    else:
        kind = "fact"
    hit = [w for w in guard["status_words"] if w in body]
    if hit:
        out.append(_v("R2", f"检测到状态词：{'、'.join(hit)}。任务状态不进记忆或知识库。"))
    if pat["update"].search(text):
        out.append(_v("R4", "检测到追加式更新小节或「以此为准」。请直接改写原句，不要追加。"))
    if zone in (roots["memory"], roots["knowledge"]) and pat["placeholder"].search(body) \
            and len(re.sub(r"\s", "", body)) < pat["placeholder_min_chars"]:
        out.append(_v("R5", "检测到占位纸条（内容已搬走的说明）。"))
    if kind != "pointer" and pat["live"].search(body):
        out.append(_v("R7", "检测到实时数字副本。知识库只记查法，数字请现查业务系统。"))
    return out


def expiry_violation(fm):
    """过期判定。格式缺失或非法不在这里报告（由 R6 / R8 负责），返回 False。"""
    try:
        ttl = int(fm.get("ttl_days"))
        age = core.age_days(fm.get("verified_at"))
    except (core.MemError, TypeError, ValueError):
        return False
    return age > ttl


def _mem(body="提交信息使用中文。", over=None):
    fields = {"id": "mem_01TESTFIXTURE000000000000", "scope": "global", "kind": "preference",
              "ttl_days": "180", "verified_at": "2026-12-01"}
    fields.update(over or {})
    head = "\n".join(f"{k}: {v}" for k, v in fields.items() if v is not None)
    return f"---\n{head}\n---\n\n{body}\n"


def selftest(cfg):
    """规则自检：直接读 fixtures.CASES（唯一样本源），不再使用 rules.py 内的 FIXTURES。"""
    from . import fixtures
    failures = []
    for rule, should, role, rel, text in fixtures.CASES:
        hits = {v["rule"] for v in check(rel, text, cfg, role)}
        if (rule in hits) != should:
            failures.append(f"{rule} @ {rel}（预期{'命中' if should else '不命中'}）")
    return len(fixtures.CASES), failures
