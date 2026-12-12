"""记忆写入：规则校验 → 租约 → 版本 CAS → 原子落盘 → 索引同步 → 幂等记录。"""
from __future__ import annotations

import json
import time

from . import rules
from .core import (MemError, atomic_write, connect, dump_doc, git, iter_files, parse_doc,
                   sha, today, to_int, ulid)
from .rules import check, check_path


def _lease_seconds(cfg):
    return int(cfg.get("concurrency", {}).get("lease_seconds", 60))


def prepare_text(rel, text, cfg, default_id=None):
    """记忆区文件自动补 id（同一路径沿用原 id）。"""
    if rel.split("/")[0] != cfg["roots"]["memory"]:
        return text
    fm, body = parse_doc(text)
    if not fm.get("id"):
        fm = {"id": default_id or "mem_" + ulid(), **fm}
    return dump_doc(fm, body)


def _row(con, rel):
    return con.execute("SELECT * FROM mem_entry WHERE path=?", (rel,)).fetchone()


def _blocked(row, actor, now):
    return bool(row and row["lease_owner"] and row["lease_owner"] != actor
                and (row["lease_until"] or 0) > now)


def _lease_conflict(rel, row):
    return {"decision": "conflict", "code": "lease_held", "path": rel, "holder": row["lease_owner"],
            "message": "该记忆正被其他 agent 租用：稍后重试，或新建条目"}


def _upsert(con, rel, fm, text, version, clear_lease=True):
    con.execute("DELETE FROM mem_entry WHERE id=? AND path<>?", (fm.get("id", ""), rel))
    con.execute(
        "INSERT INTO mem_entry(id,path,scope,kind,topic_key,body_sha,bytes,verified_at,ttl_days,version) "
        "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET id=excluded.id, scope=excluded.scope, "
        "kind=excluded.kind, topic_key=excluded.topic_key, body_sha=excluded.body_sha, bytes=excluded.bytes, "
        "verified_at=excluded.verified_at, ttl_days=excluded.ttl_days, version=excluded.version",
        (fm.get("id", ""), rel, fm.get("scope", ""), fm.get("kind", ""), fm.get("key"), sha(text),
         len(text.encode("utf-8")), fm.get("verified_at", ""), to_int(fm.get("ttl_days")) or 0, version),
    )
    if clear_lease:
        con.execute("UPDATE mem_entry SET lease_owner=NULL, lease_until=NULL WHERE path=?", (rel,))


def sync_one(con, root, rel):
    p = root / rel
    if not p.exists():
        return None
    text = p.read_text(encoding="utf-8")
    fm, _ = parse_doc(text)
    if not fm.get("id"):
        return None
    _upsert(con, rel, fm, text, to_int(fm.get("version")) or 1, clear_lease=False)
    return fm


def write_entry(root, cfg, rel, text, *, actor, role, expected_version=None, idem_key=None):
    con = connect(root, cfg)
    if idem_key:
        row = con.execute("SELECT result_json FROM idem_log WHERE idem_key=?", (idem_key,)).fetchone()
        if row:
            return {**json.loads(row["result_json"]), "idempotent_replay": True}

    is_mem = rel.split("/")[0] == cfg["roots"]["memory"]
    prior = None
    if is_mem and (root / rel).exists():
        prior = parse_doc((root / rel).read_text(encoding="utf-8"))[0].get("id")
    text = prepare_text(rel, text, cfg, default_id=prior)

    violations = check(rel, text, cfg, role)
    if violations:
        return {"decision": "reject", "path": rel, "violations": violations}

    if not is_mem:  # knowledge / skills：落盘后经 git 合入（不做租约，并发靠 PR）
        atomic_write(root / rel, text)
        return {"decision": "accept", "path": rel, "note": "非记忆区：已落盘，请经 git 提交"}

    con.execute("BEGIN IMMEDIATE")
    try:
        row = _row(con, rel)
        if row is None and (root / rel).exists():
            sync_one(con, root, rel)
            row = _row(con, rel)
        if _blocked(row, actor, time.time()):
            con.execute("ROLLBACK")
            return _lease_conflict(rel, row)
        current = row["version"] if row else 0
        if expected_version is not None and int(expected_version) != current:
            con.execute("ROLLBACK")
            return {"decision": "conflict", "code": "version_conflict", "path": rel,
                    "current_version": current,
                    "message": "版本已变化：请先读取最新内容，再基于它重新决策"}
        fm, body = parse_doc(text)
        if rules.expiry_violation(fm):
            return {"decision": "reject", "path": rel, "violations": [{
                "rule": "R6",
                "message": "verified_at 已超过 ttl_days：过期记忆不允许写入或修改",
                "route": dict(rules.ROUTES["R6"]),
            }]}
        new_version = current + 1
        fm["version"] = str(new_version)
        final = dump_doc(fm, body)
        atomic_write(root / rel, final)
        _upsert(con, rel, fm, final, new_version)
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise

    res = {"decision": "accept", "path": rel, "id": fm["id"], "version": new_version, "sha": sha(final)[:12]}
    if idem_key:
        con.execute("INSERT OR REPLACE INTO idem_log VALUES(?,?,?)",
                    (idem_key, json.dumps(res, ensure_ascii=False), today()))
    return res


def checkout(root, cfg, rel, *, actor, seconds=None):
    """编辑前租约：长流程修改记忆前先占用，防止并行覆盖。"""
    seconds = seconds or _lease_seconds(cfg)
    con = connect(root, cfg)
    con.execute("BEGIN IMMEDIATE")
    try:
        row = _row(con, rel)
        if row is None and (root / rel).exists():
            sync_one(con, root, rel)
            row = _row(con, rel)
        now = time.time()
        if _blocked(row, actor, now):
            con.execute("ROLLBACK")
            return _lease_conflict(rel, row)
        until = now + seconds
        if row:
            con.execute("UPDATE mem_entry SET lease_owner=?, lease_until=? WHERE path=?", (actor, until, rel))
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    return {"decision": "lease", "path": rel, "holder": actor,
            "version": row["version"] if row else 0,
            "lease_until": int(until) if row else None}


def release(root, cfg, rel, *, actor):
    con = connect(root, cfg)
    con.execute("UPDATE mem_entry SET lease_owner=NULL, lease_until=NULL WHERE path=? AND lease_owner=?",
                (rel, actor))
    return {"decision": "released", "path": rel}


def _tombstone(root, rel, text, actor, role, reason):
    log = root / ".mem" / "tombstones.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    rec = {"path": rel, "sha": sha(text)[:12], "actor": actor, "role": role, "reason": reason, "at": today()}
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    git(root, "add", ".mem/tombstones.log")


def remove_entry(root, cfg, rel, *, actor, role, reason):
    """作废直删。git 历史为备份；墓碑日志记录删除原因。"""
    if not reason:
        raise MemError("reason_required", "删除必须提供 --reason",
                       route={"correct_home": "（无：删除必须说明原因）", "action": "reason",
                              "retry_hint": 'memctl remove <path> --reason "<原因>"'})
    viol = check_path(rel, cfg, role)
    if viol:
        raise MemError("rejected", viol[0]["message"], viol[0]["route"])
    if rel.split("/")[0] == cfg["roots"]["knowledge"]:
        raise MemError("use_stamp", "知识章节请用：memctl knowledge review <section_id> --decision keep|rewrite|delete",
                       route={"correct_home": "knowledge/ 章节复核", "action": "review",
                              "retry_hint": "memctl knowledge review <section_id> --decision keep|rewrite|delete"})
    p = root / rel
    if not p.exists():
        raise MemError("not_found", f"{rel} 不存在")
    text = p.read_text(encoding="utf-8")
    _tombstone(root, rel, text, actor, role, reason)
    p.unlink()
    connect(root, cfg).execute("DELETE FROM mem_entry WHERE path=?", (rel,))
    return {"decision": "deleted", "path": rel, "sha": sha(text)[:12]}


def archive_entry(root, cfg, rel, *, reason):
    """Curator 专用：记忆移入 archive/（排除出默认检索）。"""
    src = root / rel
    dst = root / cfg["roots"]["archive"] / rel
    text = src.read_text(encoding="utf-8")
    fm, body = parse_doc(text)
    fm["archived_at"] = today()
    text = dump_doc(fm, body)
    atomic_write(dst, text)
    src.unlink()
    connect(root, cfg).execute("DELETE FROM mem_entry WHERE path=?", (rel,))
    _tombstone(root, rel, text, "curator", "curator", f"archived:{reason}")
    return {"decision": "archived", "from": rel, "to": dst.relative_to(root).as_posix()}


def reindex(root, cfg):
    """从文件重建记忆索引（索引可丢，文件是真相源）。"""
    con = connect(root, cfg)
    seen = []
    for rel in iter_files(root, cfg, [cfg["roots"]["memory"]]):
        if sync_one(con, root, rel):
            seen.append(rel)
    removed = 0
    for r in con.execute("SELECT path FROM mem_entry").fetchall():
        if r["path"] not in seen and not (root / r["path"]).exists():
            con.execute("DELETE FROM mem_entry WHERE path=?", (r["path"],))
            removed += 1
    return {"indexed": len(seen), "removed": removed}
