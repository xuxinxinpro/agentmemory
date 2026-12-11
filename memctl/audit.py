"""audit.py —— 防线三：Curator 独立巡检。

- 每项检查报「已查 / 总数 / 失败」；总数为 0 一律 RED（不算通过）。
- 默认只出报告；--apply 时只执行确定性动作：删占位纸条（memory/）、
  归位已标 archived_at 的条目、重建索引。其余全部进「需要拍板」清单，每日最多 10 条。
- 巡检状态是巡检时刻的快照（处理前）。
"""
import json
from collections import Counter
from pathlib import Path

from . import core, rules, write, knowledge, fixtures

MAX_AUTO = 12
MAX_MANUAL = 10
MEM_ZONES = ("memory", "knowledge", "skills")


def _md(root, zones):
    out = []
    for z in zones:
        base = root / z
        if base.exists():
            out.extend(sorted(base.rglob("*.md")))
    return out


def _fresh(v, ttl):
    try:
        return core.age_days(v) <= ttl
    except Exception:
        return False


def _status(checked, total, failed):
    if total == 0:
        return "RED"
    if checked != total or failed:
        return "FAIL"
    return "PASS"


def selfcheck(cfg):
    """规则自检的唯一入口。分母 = rules.selftest 返回的夹具数，只执行一次矩阵。"""
    from . import fixtures, rules
    total, failures = rules.selftest(cfg)          # 唯一执行点
    failures = [str(f) for f in failures]
    if total != len(fixtures.CASES):
        failures.append(f"夹具计数不一致：selftest={total}，CASES={len(fixtures.CASES)}")
    pos, neg = Counter(), Counter()
    for rule, expect, *_ in fixtures.CASES:        # 只用于计数，不加入分母
        (pos if expect else neg)[rule] += 1
    for rule in fixtures.RULES:
        if pos[rule] < 3 or neg[rule] < 3:
            failures.append(f"{rule}：正样本 {pos[rule]}、负样本 {neg[rule]}，不足 3+3")
    return total, failures                          # 分母 48，失败数 = len(failures)


def _check_section_markers(root, cfg):
    """返回 (checked, total, failures)。total = 全部知识章节数（分母），每节都必须被检查。"""
    from . import knowledge
    checked = total = 0
    failures = []
    for path in knowledge.doc_files(root):
        full = Path(root) / path
        _, secs = knowledge.sections(full.read_text(encoding="utf-8"))
        for s in secs:
            total += 1
            checked += 1
            missing = [k for k in ("id", "verified_at") if not s.get(k)]
            if missing:
                failures.append(f"{Path(path).as_posix()} §{s['title']}：缺 {'/'.join(missing)}")
    return checked, total, failures


def run_full(root, cfg, *, apply=False):
    run_id = core.ulid()
    today = core.today()
    max_bytes = int(cfg["guard"]["max_bytes"])

    write.reindex(root, cfg)              # 先让索引与文件对齐
    con = core.connect(root, cfg)

    # 读取全部文档（解析失败单独计数，不静默跳过）
    texts, parse_err = {}, []
    for p in _md(root, MEM_ZONES + ("archive",)):
        rel = p.relative_to(root).as_posix()
        try:
            text = p.read_text(encoding="utf-8")
            fm, _body = core.parse_doc(text)
            texts[rel] = (fm, text)
        except Exception as e:
            parse_err.append(f"{rel}: {e}")

    rows = []

    def add(name, checked, total, items):
        rows.append({"name": name, "checked": checked, "total": total,
                     "failed": len(items), "items": items})

    add("文件可解析", len(texts) + len(parse_err), len(_md(root, MEM_ZONES + ("archive",))),
        parse_err)

    mem_rel = [r for r in texts if r.startswith("memory/")]
    mem_total = len(_md(root, ("memory",)))

    expired = [r for r in mem_rel
               if not _fresh(str(texts[r][0].get("verified_at", "")),
                             int(texts[r][0].get("ttl_days") or 0))]
    add("记忆条目过期", len(mem_rel), mem_total, expired)

    oversize = [r for r in mem_rel if len(texts[r][1].encode("utf-8")) > max_bytes]
    add("记忆体量超限", len(mem_rel), mem_total, oversize)

    viol = {}
    for r, (_fm, text) in texts.items():
        if r.startswith("archive/"):
            continue
        for v in rules.check(r, text, cfg, "curator"):
            viol.setdefault(r, set()).add(v.get("rule"))

    def by_rule(name, rule_set):
        rels = [r for r in texts if r.split("/", 1)[0] in MEM_ZONES]
        hit = [r for r in rels if viol.get(r, set()) & rule_set]
        add(name, len(rels), len(_md(root, MEM_ZONES)), hit)
        return hit

    status_hit = by_rule("状态词污染（R2）", {"R2"})
    placeholder_hit = by_rule("占位纸条残留（R5）", {"R5"})
    other_hit = by_rule("其他规则违规（R3/R4/R6/R7/R8）", {"R3", "R4", "R6", "R7", "R8"})

    # 章节：总数 = 全部章节；失败 = 无标识章节 + 待复核章节
    checked, total, failures = _check_section_markers(root, cfg)
    add("章节无对证标识", checked, total, failures)
    stale = knowledge.current_stale(root, cfg, con)
    stale_items = [f"{s['section']} {s['path']} ({s['reason']})" for s in stale]
    add("章节待复核", total, total, stale_items)

    # 归档越界
    arch_all = _md(root, ("archive",))
    arch_mem = [r for r in mem_rel if "archived_at" in texts[r][0]]
    arch_bad = [r for r in texts if r.startswith("archive/")
                and "archived_at" not in texts[r][0]]
    arch_items = [f"{r}: 已标 archived_at 但仍在 memory/" for r in arch_mem] + \
                 [f"{r}: 在 archive/ 但缺 archived_at" for r in arch_bad]
    add("归档越界", len(mem_rel) + len(_md(root, ("archive",))), mem_total + len(arch_all), arch_items)

    # 重复与矛盾（同 topic_key 或同正文）
    total_rows = con.execute("SELECT COUNT(*) FROM mem_entry").fetchone()[0]
    dup = con.execute(
        "SELECT path FROM mem_entry WHERE "
        "(topic_key IS NOT NULL AND topic_key IN "
        "  (SELECT topic_key FROM mem_entry WHERE topic_key IS NOT NULL "
        "   GROUP BY topic_key HAVING COUNT(*) > 1)) "
        "OR body_sha IN (SELECT body_sha FROM mem_entry GROUP BY body_sha HAVING COUNT(*) > 1)"
    ).fetchall()
    dup_items = [r[0] for r in dup]
    add("重复与矛盾条目", total_rows, mem_total, dup_items)

    st_total, st_failures = selfcheck(cfg)
    add("规则与配置自检", st_total, st_total, st_failures)

    # 规划自动动作（确定性）
    auto_plan = [("remove", r, "R5 占位纸条") for r in placeholder_hit if r.startswith("memory/")]
    auto_plan += [("archive", r, "已标 archived_at") for r in arch_mem]

    for r in rows:
        r["status"] = _status(r["checked"], r["total"], r["failed"])
        con.execute(
            "INSERT INTO audit_run(run_id,run_date,check_name,checked,total,failed,status) "
            "VALUES(?,?,?,?,?,?,?)",
            (run_id, today, r["name"], r["checked"], r["total"], r["failed"], r["status"]))
    con.commit()
    con.close()

    auto_done = []
    if apply:
        for kind, r, why in auto_plan:
            if kind == "remove":
                write.remove_entry(root, cfg, r, actor="curator", role="curator", reason=why)
                auto_done.append(f"删除 {r}（{why}）")
            else:
                write.archive_entry(root, cfg, r, reason=why)
                auto_done.append(f"归位 {r}（{why}）")
        write.reindex(root, cfg)

    # 需要拍板的清单（每日最多 MAX_MANUAL 条）
    manual = []
    manual += [f"过期 · {r} → 核实后把 verified_at 改为今天；若已不成立，memctl remove {r} --reason ..."
               for r in expired]
    manual += [f"待复核 · {s['section']}（{s['path']}，{s['reason']}）→ "
               f"memctl knowledge review {s['section']} --decision keep|rewrite|delete"
               for s in stale]
    manual += [f"状态词 · {r} → 进度去向 TODO.md 或 Issue，从记忆中删除该句" for r in status_hit]
    manual += [f"规则违规 · {r}（{', '.join(sorted(x for x in viol[r] if x))}）→ 按拦截提示的正确出路处理"
               for r in other_hit]
    manual += [f"占位纸条 · {r} → 删除（knowledge/skills 不做自动删除）"
               for r in placeholder_hit if not r.startswith("memory/")]
    manual += [f"重复或矛盾 · {r} → 合并为一条，改写而非并存" for r in dup_items]
    manual += [f"无标识章节 · {x} → memctl knowledge annotate <dir> --code-root <dir>" for x in failures]
    manual += [f"归档不一致 · {x}" for x in arch_items if "archive/" in x and x not in
               [f"{r}: 已标 archived_at 但仍在 memory/" for r in arch_mem]]
    manual += [f"规则自检 · {x}" for x in st_failures]

    ok = all(r["status"] == "PASS" for r in rows)
    text = _render(today, run_id, rows, auto_plan, auto_done, manual)
    rep_dir = root / "reports"
    rep_dir.mkdir(exist_ok=True)
    rep_path = rep_dir / f"{today}.md"
    core.atomic_write(rep_path, text)
    return {"run_id": run_id, "ok": ok, "rows": rows, "auto_done": auto_done,
            "manual_total": len(manual), "report": rep_path.as_posix(), "text": text}


def _render(today, run_id, rows, auto_plan, auto_done, manual):
    L = [f"# 巡检日报 {today}", f"run_id: `{run_id}`",
         "状态为巡检时刻（处理前）的快照。", "",
         "| 检查项 | 已查 | 总数 | 失败 | 状态 |", "|---|---:|---:|---:|---|"]
    for r in rows:
        L.append(f"| {r['name']} | {r['checked']} | {r['total']} | {r['failed']} | {r['status']} |")
    L += ["", f"## 已自动处理（不超过 {MAX_AUTO} 项）"]
    if auto_done:
        L += [f"- {x}" for x in auto_done[:MAX_AUTO]]
    elif auto_plan:
        L.append(f"- 可自动处理 {len(auto_plan)} 项，执行 `memctl audit full --apply`")
    else:
        L.append("- （无）")
    L += ["", f"## 需要你拍板（不超过 {MAX_MANUAL} 条，共 {len(manual)} 条）"]
    L += [f"{i}. {x}" for i, x in enumerate(manual[:MAX_MANUAL], 1)] or ["（无）"]
    return "\n".join(L) + "\n"
