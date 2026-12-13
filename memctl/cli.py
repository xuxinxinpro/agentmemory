"""cli.py —— memctl 命令入口。

退出码：0 成功；1 拒绝或失败；2 被钩子拦截；3 版本冲突（对应 409）。
统一写入路径：memctl write --scope S --kind K --file D.md [--path memory/x.md] --idem-key KEY
"""
import argparse
import json
import os
import secrets
import sys
from pathlib import Path

from . import core, write, knowledge, search, context, audit, hook

DECISION_CODE = {"accept": 0, "deleted": 0, "archived": 0, "lease": 0,
                 "released": 0, "reject": 1, "conflict": 3}


def _role():
    return core.resolve_role()


def _actor(a):
    return getattr(a, "actor", None) or os.environ.get("MEMCTL_ACTOR") or _role()


def _out(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _show(x):
    _out(x if x is not None else {"ok": True})
    if isinstance(x, dict) and x.get("decision") == "conflict":
        return 3
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="memctl", description="多 Agent 记忆系统命令行")
    sub = p.add_subparsers(dest="cmd", required=True)

    w = sub.add_parser("write", help="写入记忆条目（租约 + CAS + 幂等）")
    w.add_argument("--scope", required=True, help="global 或 project:<id>")
    w.add_argument("--kind", required=True, choices=["preference", "policy", "pointer", "fact"])
    w.add_argument("--file", required=True, help="草稿文件（可含 frontmatter）")
    w.add_argument("--path", help="目标相对路径，默认 memory/<草稿文件名>")
    w.add_argument("--expected-version", type=int, help="CAS：读取时的 version")
    w.add_argument("--idem-key", required=True, help="客户端持久化的随机 128 位键（memctl idem-key 生成）")
    w.add_argument("--actor")

    co = sub.add_parser("checkout", help="取得写入租约")
    co.add_argument("path")
    co.add_argument("--seconds", type=int)
    co.add_argument("--actor")

    rl = sub.add_parser("release", help="释放写入租约")
    rl.add_argument("path")
    rl.add_argument("--actor")

    rm = sub.add_parser("remove", help="删除记忆条目（留墓碑）")
    rm.add_argument("path")
    rm.add_argument("--reason", required=True)
    rm.add_argument("--actor")

    ar = sub.add_parser("archive", help="归档记忆条目到 archive/（仅 curator / human）")
    ar.add_argument("path")
    ar.add_argument("--reason", required=True)
    ar.add_argument("--actor")

    sub.add_parser("reindex", help="从文件重建 SQLite 索引")
    sub.add_parser("idem-key", help="生成客户端幂等键（随机 128 位）")

    kn = sub.add_parser("knowledge", help="防线二：章节依赖与对证")
    ks = kn.add_subparsers(dest="kcmd", required=True)
    ka = ks.add_parser("annotate", help="为知识文件的章节补对证标识（每次一个或多个文件）")
    ka.add_argument("files", nargs="+")
    ka.add_argument("--code-root", default=".")
    st = ks.add_parser("stamp", help="记录依赖基线（不清除待复核）")
    st.add_argument("--all", action="store_true")
    sa = ks.add_parser("stale", help="待复核章节")
    sa.add_argument("--count", action="store_true", help="只输出数量（供发版门禁）")
    rv = ks.add_parser("review", help="复核一个章节（仅 curator / human）")
    rv.add_argument("section")
    rv.add_argument("--decision", required=True, choices=["keep", "rewrite", "delete"])
    rv.add_argument("--file", help="rewrite 时的新章节内容文件")
    rv.add_argument("--by", required=True)

    fl = sub.add_parser("flag", help="举旗（干活 AI 的唯一出口）")
    fs = fl.add_subparsers(dest="fcmd", required=True)
    fa = fs.add_parser("add")
    fa.add_argument("--section", required=True)
    fa.add_argument("--evidence", required=True)
    fa.add_argument("--by", required=True)
    fs.add_parser("list")

    au = sub.add_parser("audit", help="防线三：巡检")
    aus = au.add_subparsers(dest="acmd", required=True)
    af = aus.add_parser("full")
    af.add_argument("--apply", action="store_true", help="执行确定性自动处理（仅 curator / human）")
    aus.add_parser("self-test", help="只跑规则自检")

    ev = sub.add_parser("eval", help="检索评测")
    evs = ev.add_subparsers(dest="ecmd", required=True)
    er = evs.add_parser("retrieval")
    er.add_argument("--cases", required=True)
    er.add_argument("--k", type=int)

    se = sub.add_parser("search", help="检索（默认不含 archive/）")
    se.add_argument("query")
    se.add_argument("--scope")
    se.add_argument("--k", type=int, default=3)
    se.add_argument("--include-archive", action="store_true")

    cx = sub.add_parser("context", help="会话上下文（现算，不落盘）")
    cx.add_argument("--task")

    p_hook = sub.add_parser("hook")
    p_hook.add_argument("mode", choices=["pretool", "guard", "post-commit"])
    p_hook.add_argument("--rev", default=None, help="guard：检查该提交（如 HEAD），而非暂存区")
    return p


def _knowledge_annotate(a, root, cfg):
    root = Path(root)
    out = []
    for f in a.files:
        p = Path(f) if Path(f).is_absolute() else root / f
        try:
            rel = p.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            raise core.MemError("outside_root", f"{f} 不在仓库内")
        if rel.split("/", 1)[0] not in knowledge.DOC_ZONES:
            raise core.MemError("not_doc_zone", f"{rel} 不在 knowledge/ 或 skills/，不能标注对证")
        ids = knowledge.annotate(root, rel, code_root=a.code_root)
        out.append({"file": rel, "sections": ids})
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _dispatch(a, root, cfg):
    if a.cmd == "hook":
        if a.mode == "guard":
            return hook.guard(root, cfg, rev=a.rev)
        if a.mode == "pretool":
            try:
                payload = json.load(sys.stdin)
            except Exception as e:
                print(f"[memctl] 无法解析钩子输入（fail-closed）：{e}", file=sys.stderr)
                return 2
            code, msg = hook.pretool(payload, root, cfg)
            if msg:
                print(msg, file=sys.stderr)
            return code
        marked = hook.post_commit(root, cfg)
        print(f"[memctl] 依赖变更标记 {len(marked)} 个章节待复核", file=sys.stderr)
        return 0

    role = _role()

    if a.cmd == "write":
        draft = Path(a.file).read_text(encoding="utf-8")
        fm, body = core.parse_doc(draft)
        fm["scope"] = a.scope
        fm["kind"] = a.kind
        rel = a.path or f"memory/{Path(a.file).stem}.md"
        text = core.dump_doc(fm, body)
        res = write.write_entry(root, cfg, rel, text, actor=_actor(a), role=role,
                                expected_version=a.expected_version, idem_key=a.idem_key)
        _out(res)
        return DECISION_CODE.get(res.get("decision"), 1)

    if a.cmd == "checkout":
        return _show(write.checkout(root, cfg, a.path, actor=_actor(a), seconds=a.seconds))
    if a.cmd == "release":
        return _show(write.release(root, cfg, a.path, actor=_actor(a)))
    if a.cmd == "remove":
        return _show(write.remove_entry(root, cfg, a.path, actor=_actor(a), role=role,
                                        reason=a.reason))
    if a.cmd == "archive":
        return _show(write.archive_entry(root, cfg, a.path, reason=a.reason,
                                         role=role, actor=_actor(a)))
    if a.cmd == "reindex":
        return _show(write.reindex(root, cfg))

    if a.cmd == "knowledge":
        if a.kcmd == "annotate":
            return _knowledge_annotate(a, root, cfg)
        con = core.connect(root, cfg)
        try:
            if a.kcmd == "stamp":
                n = knowledge.stamp(root, con)
                _out({"stamped": n})
                return 0
            if a.kcmd == "stale":
                rows = knowledge.current_stale(root, cfg, con)
                if a.count:
                    print(len(knowledge.stale_section_ids(root, cfg)))
                    return 0
                _out({"stale": rows})
                return 0
            if a.kcmd == "review":
                new_text = Path(a.file).read_text(encoding="utf-8") if a.file else None
                _out(knowledge.review(root, con, a.section, a.decision,
                                      role=role, by=a.by, new_text=new_text))
                return 0
        finally:
            con.close()

    if a.cmd == "flag":
        if a.fcmd == "list":
            _out(knowledge.load_flags(root))
            return 0
        con = core.connect(root, cfg)
        try:
            _out(knowledge.flag_add(root, con, a.section, a.evidence, a.by))
        finally:
            con.close()
        return 0

    if a.cmd == "audit":
        if a.acmd == "self-test":
            total, failures = audit.selfcheck(cfg)
            st = {"checked": total, "total": total, "failed": len(failures), "problems": failures}
            _out(st)
            return 0 if st["total"] > 0 and st["failed"] == 0 else 1
        if a.apply and role not in ("curator", "human"):
            raise core.MemError("forbidden", "--apply 只能由 curator 或 human 执行")
        res = audit.run_full(root, cfg, apply=a.apply)
        print(res["text"])
        return 0 if res["ok"] else 1

    if a.cmd == "eval":
        k = a.k or int(cfg["eval"]["k"])
        cases = [json.loads(ln) for ln in Path(a.cases).read_text(encoding="utf-8").splitlines()
                 if ln.strip() and not ln.lstrip().startswith("#")]
        hit, miss = [], []
        for c in cases:
            got = search.search(root, cfg, c["q"], k=k)
            ids = [h["path"] for h in got] + [h["anchor"] for h in got if h["anchor"]]
            (hit if any(c["expect"] in x for x in ids) else miss).append(c["q"])
        rate = len(hit) / len(cases) if cases else 0.0
        _out({"hit": len(hit), "total": len(cases), "rate": round(rate, 3), "miss": miss})
        return 0 if cases and rate >= float(cfg["eval"]["min_rate"]) else 1

    if a.cmd == "search":
        _out(search.search(root, cfg, a.query, k=a.k, scope=a.scope,
                           include_archive=a.include_archive))
        return 0

    if a.cmd == "context":
        print(context.build(root, cfg, task=a.task))
        return 0

    return 1


def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        if a.cmd == "idem-key":
            print(secrets.token_hex(16))
            return 0
        if a.cmd == "hook":
            try:
                root = core.find_root()
                cfg = core.load_config(root)
            except core.MemError:
                return 0  # 不在 memctl 项目内：不干预
            return _dispatch(a, root, cfg)
        root = core.find_root()
        cfg = core.load_config(root)
        return _dispatch(a, root, cfg)
    except core.MemError as e:
        _out({"error": e.code, "message": e.message, "route": e.route})
        return e.exit_code


if __name__ == "__main__":
    sys.exit(main())
