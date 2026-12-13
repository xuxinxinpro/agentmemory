"""同一台机器上多个 git worktree 共享的协调库。

位置：<git common dir>/memctl/shared.db，所有 worktree 共用，不进版本库。
权威：租约、幂等、版本号、规范正文、写入日志。mem.db 只是可重建的索引。
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from pathlib import Path

from .core import MemError, parse_doc, sha, to_int

SHARED_SCHEMA = """
CREATE TABLE IF NOT EXISTS entry_head (
  path TEXT PRIMARY KEY,
  id TEXT NOT NULL,
  version INTEGER NOT NULL CHECK (version >= 1),
  body_sha TEXT NOT NULL,
  text TEXT NOT NULL,
  updated_by TEXT NOT NULL,
  updated_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_entry_head_id ON entry_head(id);
CREATE TABLE IF NOT EXISTS lease (
  path TEXT PRIMARY KEY,
  holder TEXT NOT NULL,
  until REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS idem (
  idem_key TEXT PRIMARY KEY,
  result_json TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS write_log (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  at REAL NOT NULL,
  actor TEXT NOT NULL,
  path TEXT NOT NULL,
  decision TEXT NOT NULL,
  code TEXT,
  version INTEGER
);
"""


def shared_db_path(root):
    out = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True, check=True).stdout.strip()
    return Path(out) / "memctl" / "shared.db"


def _retry_locked(fn, attempts=6):
    """SQLite 首次建表/切 WAL 时可能与其他连接抢锁，短暂退避重试。"""
    for i in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            text = str(e).lower()
            if ("locked" not in text and "busy" not in text) or i == attempts - 1:
                raise
            time.sleep(0.05 * (i + 1))


def connect_shared(root):
    p = shared_db_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA busy_timeout=10000")   # 先设超时，再切 WAL
        _retry_locked(lambda: con.execute("PRAGMA journal_mode=WAL"))
        _retry_locked(lambda: con.executescript(SHARED_SCHEMA))
    except BaseException:
        con.close()
        raise
    return con


def connect_shared_ro(root):
    p = shared_db_path(root)
    if not p.is_file():
        return None
    con = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def record(con, actor, path, decision, code=None, version=None):
    con.execute(
        "INSERT INTO write_log(at,actor,path,decision,code,version) VALUES(?,?,?,?,?,?)",
        (time.time(), actor, path, decision, code, version),
    )


def log_event(root, actor, path, decision, code=None, version=None):
    con = connect_shared(root)
    try:
        record(con, actor, path, decision, code, version)
    finally:
        con.close()


def adopt(con, rel, text):
    """首次进入共享库：以当前文件为基线。调用方必须已持有写事务。"""
    fm, _ = parse_doc(text)
    if not fm.get("id"):
        raise MemError("no_id", f"{rel} 缺少 id，无法纳入共享库")
    dup = con.execute("SELECT path FROM entry_head WHERE id=? AND path<>?",
                      (fm["id"], rel)).fetchone()
    if dup:
        raise MemError("id_taken", f"{rel} 的 id 已被 {dup['path']} 占用")
    try:
        con.execute(
            "INSERT INTO entry_head(path,id,version,body_sha,text,updated_by,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (rel, fm["id"], to_int(fm.get("version")) or 1, sha(text), text, "adopt", time.time()),
        )
    except sqlite3.IntegrityError as e:
        raise MemError("id_taken", f"{rel} 的 id 已被其他路径占用") from e
    return con.execute("SELECT * FROM entry_head WHERE path=?", (rel,)).fetchone()


def drop_head(con, rel):
    row = con.execute("SELECT version FROM entry_head WHERE path=?", (rel,)).fetchone()
    con.execute("DELETE FROM lease WHERE path=?", (rel,))
    con.execute("DELETE FROM entry_head WHERE path=?", (rel,))
    return row["version"] if row else 0
