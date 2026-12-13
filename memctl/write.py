"""记忆写入：规则校验 → 租约 → 版本 CAS → 原子落盘 → 索引同步 → 幂等记录。"""
from __future__ import annotations

import json
import time

from . import rules
from .core import (MemError, atomic_write, connect, dump_doc, git, iter_files, parse_doc,
                   sha, today, to_int, ulid)
from .rules import check, check_path
from .shared import adopt, connect_shared, drop_head, log_event, record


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


def _lease_conflict(rel, holder):
    return {"decision": "conflict", "code": "lease_held", "path": rel, "holder": holder,
            "message": "该记忆正被其他 agent 租用：稍后重试，或新建条目"}


def _upsert(con, rel, fm, text, version):
    con.execute("DELETE FROM mem_entry WHERE id=? AND path<>?", (fm.get("id", ""), rel))
    con.execute(
        "INSERT INTO mem_entry(id,path,scope,kind,topic_key,body_sha,bytes,verified_at,ttl_days,version) "
        "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET id=excluded.id, scope=excluded.scope, "
        "kind=excluded.kind, topic_key=excluded.topic_key, body_sha=excluded.body_sha, bytes=excluded.bytes, "
        "verified_at=excluded.verified_at, ttl_days=excluded.ttl_days, version=excluded.version",
        (fm.get("id", ""), rel, fm.get("scope", ""), fm.get("kind", ""), fm.get("key"), sha(text),
         len(text.encode("utf-8")), fm.get("verified_at", ""), to_int(fm.get("ttl_days")) or 0, version),
    )


def sync_one(con, root, rel):
    p = root / rel
    if not p.exists():
        return None
    text = p.read_text(encoding="utf-8")
    fm, _ = parse_doc(text)
    if not fm.get("id"):
        return None
    _upsert(con, rel, fm, text, to_int(fm.get("version")) or 1)
    return fm


def _stale(rel, head, code):
    msg = {
        "version_required": "已有条目更新必须带 --expected-version；先读 current_text 再写",
        "version_conflict": "版本已变化：以 current_text 为最新内容，重新决策后用 current_version 再写",
    }[code]
    return {"decision": "conflict", "code": code, "path": rel,
            "current_version": head["version"] if head else 0,
            "current_text": head["text"] if head else None,
            "message": msg}


def _restore(path, old):
    if old is None:
        path.unlink(missing_ok=True)
    else:
        atomic_write(path, old)


def _index(root, cfg, rel):
    idx = connect(root, cfg)
    try:
        sync_one(idx, root, rel)
    finally:
        idx.close()


def write_entry(root, cfg, rel, text, *, actor, role, expected_version=None, idem_key=None):
    is_mem = rel.split("/")[0] == cfg["roots"]["memory"]
    prior = None
    if is_mem and (root / rel).exists():
        prior = parse_doc((root / rel).read_text(encoding="utf-8"))[0].get("id")
    text = prepare_text(rel, text, cfg, default_id=prior)

    violations = check(rel, text, cfg, role)
    if violations:
        log_event(root, actor, rel, "reject", violations[0]["rule"])
        return {"decision": "reject", "path": rel, "violations": violations}

    if not is_mem:
        atomic_write(root / rel, text)
        return {"decision": "accept", "path": rel,
                "note": "非记忆区：已落盘，请经 git 提交"}

    return _write_memory(root, cfg, rel, text, actor=actor,
                         expected_version=expected_version, idem_key=idem_key)


def _write_memory(root, cfg, rel, text, *, actor, expected_version, idem_key):
    path = root / rel
    con = connect_shared(root)
    now = time.time()
    st = {"old": None, "wrote": False, "committed": False}

    def finish(res, decision, code=None, version=None):
        # 所有出口都经过这里：记日志并提交，事务不会悬空
        con.execute("INSERT INTO write_log(at,actor,path,decision,code,version) VALUES(?,?,?,?,?,?)",
                    (now, actor, rel, decision, code, version))
        con.execute("COMMIT")
        st["committed"] = True
        return res

    try:
        con.execute("BEGIN IMMEDIATE")
        st["old"] = path.read_text(encoding="utf-8") if path.exists() else None
        # 幂等检查必须在锁内
        if idem_key:
            hit = con.execute("SELECT result_json FROM idem WHERE idem_key=?", (idem_key,)).fetchone()
            if hit:
                return finish({**json.loads(hit["result_json"]), "idempotent_replay": True},
                              "replay")
        head = con.execute("SELECT * FROM entry_head WHERE path=?", (rel,)).fetchone()
        if head is None and st["old"] is not None:
            try:
                head = adopt(con, rel, st["old"])
            except MemError as e:
                if e.code == "id_taken":
                    return finish({"decision": "conflict", "code": "id_taken", "path": rel,
                                   "current_version": 0, "message": e.message},
                                  "conflict", "id_taken", 0)
                if e.code == "no_id":
                    return finish({"decision": "reject", "path": rel, "violations": [{
                        "rule": "R8", "message": e.message,
                        "route": dict(rules.ROUTES["R8"]),
                    }]}, "reject", "no_id", 0)
                raise
        lease = con.execute("SELECT holder, until FROM lease WHERE path=?", (rel,)).fetchone()
        if lease and lease["holder"] != actor and lease["until"] > now:
            return finish(_lease_conflict(rel, lease["holder"]), "conflict", "lease_held")
        current = head["version"] if head else 0
        if head is not None and expected_version is None:
            return finish(_stale(rel, head, "version_required"),
                          "conflict", "version_required", current)
        if expected_version is not None and int(expected_version) != current:
            return finish(_stale(rel, head, "version_conflict"),
                          "conflict", "version_conflict", current)
        fm, body = parse_doc(text)
        dup = con.execute("SELECT path FROM entry_head WHERE id=? AND path<>?",
                          (fm.get("id", ""), rel)).fetchone()
        if dup:
            return finish({"decision": "conflict", "code": "id_taken", "path": rel,
                           "holder_path": dup["path"],
                           "message": "该 id 已被其他路径占用：生成新 id，不要复制已有条目"},
                          "conflict", "id_taken", current)
        if rules.expiry_violation(fm):
            return finish({"decision": "reject", "path": rel, "violations": [{
                "rule": "R6",
                "message": "verified_at 已超过 ttl_days：过期记忆不允许写入或修改",
                "route": dict(rules.ROUTES["R6"]),
            }]}, "reject", "R6", current)
        new_version = current + 1
        fm["version"] = str(new_version)
        final = dump_doc(fm, body)
        atomic_write(path, final)
        st["wrote"] = True
        con.execute(
            "INSERT INTO entry_head(path,id,version,body_sha,text,updated_by,updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET id=excluded.id, "
            "version=excluded.version, body_sha=excluded.body_sha, text=excluded.text, "
            "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
            (rel, fm["id"], new_version, sha(final), final, actor, now))
        con.execute("DELETE FROM lease WHERE path=?", (rel,))
        res = {"decision": "accept", "path": rel, "id": fm["id"],
               "version": new_version, "sha": sha(final)[:12]}
        if idem_key:
            con.execute("INSERT OR REPLACE INTO idem(idem_key,result_json,created_at) VALUES(?,?,?)",
                        (idem_key, json.dumps(res, ensure_ascii=False), now))
        res = finish(res, "accept", None, new_version)
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        if st["wrote"] and not st["committed"]:
            _restore(path, st["old"])
        raise
    finally:
        con.close()
    _index(root, cfg, rel)     # 索引失败可重建，不影响已提交的结果
    return res


def checkout(root, cfg, rel, *, actor, seconds=None):
    """编辑前租约：长流程修改记忆前先占用，防止并行覆盖。"""
    seconds = seconds or _lease_seconds(cfg)
    con = connect_shared(root)
    try:
        con.execute("BEGIN IMMEDIATE")
        head = con.execute("SELECT version FROM entry_head WHERE path=?", (rel,)).fetchone()
        if head is None and (root / rel).exists():
            head = adopt(con, rel, (root / rel).read_text(encoding="utf-8"))
        now = time.time()
        lease = con.execute("SELECT holder, until FROM lease WHERE path=?", (rel,)).fetchone()
        if lease and lease["holder"] != actor and lease["until"] > now:
            con.execute("COMMIT")
            return _lease_conflict(rel, lease["holder"])
        until = now + seconds
        if head:
            con.execute("INSERT OR REPLACE INTO lease(path,holder,until) VALUES(?,?,?)",
                        (rel, actor, until))
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()
    return {"decision": "lease", "path": rel, "holder": actor,
            "version": head["version"] if head else 0,
            "lease_until": int(until) if head else None}


def release(root, cfg, rel, *, actor):
    con = connect_shared(root)
    try:
        con.execute("DELETE FROM lease WHERE path=? AND holder=?", (rel, actor))
    finally:
        con.close()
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

    con = connect_shared(root)
    try:
        con.execute("BEGIN IMMEDIATE")
        old_version = drop_head(con, rel)
        record(con, actor, rel, "deleted", "remove", old_version)
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()

    _tombstone(root, rel, text, actor, role, reason)
    p.unlink()

    idx = connect(root, cfg)
    try:
        idx.execute("DELETE FROM mem_entry WHERE path=?", (rel,))
    finally:
        idx.close()

    return {"decision": "deleted", "path": rel, "sha": sha(text)[:12]}


def archive_entry(root, cfg, rel, *, reason, role="curator", actor=None):
    """Curator 专用：记忆移入 archive/（排除出默认检索）。"""
    if role not in ("curator", "human"):
        raise MemError(
            "role_denied",
            "archive 仅 curator 或 human 可执行；agent 请举旗，由 curator 归档。",
            route={"correct_home": "curator 巡检 / 人工终端", "action": "archive",
                   "retry_hint": "export MEMCTL_ROLE=human 后重试，或交给 curator"},
        )
    src = root / rel
    dst = root / cfg["roots"]["archive"] / rel
    text = src.read_text(encoding="utf-8")
    fm, body = parse_doc(text)
    fm["archived_at"] = today()
    text = dump_doc(fm, body)

    con = connect_shared(root)
    try:
        con.execute("BEGIN IMMEDIATE")
        old_version = drop_head(con, rel)
        record(con, actor or role, rel, "archived", "archive", old_version)
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()

    atomic_write(dst, text)
    src.unlink()

    idx = connect(root, cfg)
    try:
        idx.execute("DELETE FROM mem_entry WHERE path=?", (rel,))
    finally:
        idx.close()

    _tombstone(root, rel, text, actor or role, role, f"archived:{reason}")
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
