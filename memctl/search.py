"""search.py —— 检索。默认只查 memory/、knowledge/、skills/；archive/ 需显式开启。

不建全文索引（避免索引与文件漂移）：每次直接读文件。规模小时足够，结果与磁盘一致。
"""
import re

from . import core, knowledge

WORD_RE = re.compile(r"[a-z0-9_.\-]+|[\u4e00-\u9fff]+")
CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokens(q):
    out = []
    for run in WORD_RE.findall(q.lower()):
        if CJK_RE.fullmatch(run):
            out.append(run)
            out.extend(run[i:i + 2] for i in range(len(run) - 1))  # 二字切分
        else:
            out.append(run)
    return list(dict.fromkeys(t for t in out if t))


def _fresh(v, ttl):
    try:
        return core.age_days(v) <= ttl
    except Exception:
        return False


def _units(root, cfg, include_archive):
    zones = ["memory", "knowledge", "skills"] + (["archive"] if include_archive else [])
    for z in zones:
        base = root / z
        if not base.exists():
            continue
        for p in sorted(base.rglob("*.md")):
            rel = p.relative_to(root).as_posix()
            text = p.read_text(encoding="utf-8")
            if z in ("memory", "archive"):
                try:
                    fm, body = core.parse_doc(text)
                except Exception:
                    continue
                yield {"path": rel, "anchor": str(fm.get("id", "")), "title": "",
                       "text": body, "fm": fm, "memory": True, "verified": ""}
            else:
                lines, secs = knowledge.sections(text)
                pre_end = secs[0]["start"] if secs else len(lines)
                pre = "".join(lines[:pre_end])
                if pre.strip():
                    yield {"path": rel, "anchor": "", "title": "", "text": pre,
                           "fm": {}, "memory": False, "verified": ""}
                for sec in secs:
                    yield {"path": rel, "anchor": sec["attrs"].get("id", ""),
                           "title": sec["title"],
                           "text": "".join(lines[sec["heading"]:sec["end"]]),
                           "fm": {}, "memory": False,
                           "verified": sec["attrs"].get("verified_at", "")}


def search(root, cfg, query, *, k=3, scope=None, include_archive=False):
    toks = tokens(query)
    if not toks:
        return []
    con = core.connect(root, cfg)
    try:
        stale = {r[0] for r in con.execute("SELECT section_id FROM stale_section")}
    finally:
        con.close()
    mem_ttl = cfg["guard"]["ttl_days"]
    sec_ttl = int(cfg.get("knowledge", {}).get("section_ttl_days", 90))

    hits = []
    for u in _units(root, cfg, include_archive):
        fm = u["fm"]
        if scope and u["memory"] and fm.get("scope") not in (scope, "global"):
            continue
        title, text = u["title"].lower(), u["text"].lower()
        score = 0
        for t in toks:
            c = text.count(t)
            if c:
                score += min(c, 5) * (2 if len(t) >= 2 else 1)
            if t in title:
                score += 3
        if not score:
            continue
        flags = []
        if u["anchor"] and u["anchor"] in stale:
            flags.append("待复核")
        if u["memory"]:
            ttl = int(fm.get("ttl_days") or mem_ttl.get(str(fm.get("kind")), 0) or 0)
            if not _fresh(str(fm.get("verified_at", "")), ttl):
                flags.append("已过期")
        elif u["anchor"] and not _fresh(u["verified"], sec_ttl):
            flags.append("待核实")
        if u["path"].startswith("archive/"):
            score *= 0.5
            flags.append("归档")
        hits.append({
            "path": u["path"], "anchor": u["anchor"], "title": u["title"],
            "score": round(score, 2), "flags": flags,
            "snippet": re.sub(r"\s+", " ", u["text"])[:160],
        })
    hits.sort(key=lambda h: (-h["score"], h["path"]))
    return hits[:k]
