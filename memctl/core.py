"""公共基础：项目根定位、配置、frontmatter、ULID、SQLite 索引、git、文件遍历。仅依赖标准库。"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import tempfile
import time
from datetime import date
from pathlib import Path

CONFIG_REL = ".mem/config.json"
ZONES = ("memory", "knowledge", "skills", "archive")
_FM = re.compile(r"\A---\n(.*?)\n---\n", re.S)
_ALPHA = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

SCHEMA = """
CREATE TABLE IF NOT EXISTS mem_entry (
  id TEXT PRIMARY KEY,
  path TEXT NOT NULL UNIQUE,
  scope TEXT NOT NULL,
  kind TEXT NOT NULL,
  topic_key TEXT,
  body_sha TEXT,
  bytes INTEGER NOT NULL DEFAULT 0,
  verified_at TEXT,
  ttl_days INTEGER,
  version INTEGER NOT NULL DEFAULT 1,
  lease_owner TEXT,
  lease_until REAL
);
CREATE TABLE IF NOT EXISTS idem_log (
  idem_key TEXT PRIMARY KEY,
  result_json TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_run (
  run_id TEXT NOT NULL,
  run_date TEXT NOT NULL,
  check_name TEXT NOT NULL,
  checked INTEGER NOT NULL CHECK (checked >= 0),
  total INTEGER NOT NULL CHECK (total >= 0),   -- 允许 0，但 status 必须为 RED（由 audit 强制）
  failed INTEGER NOT NULL CHECK (failed >= 0),
  status TEXT NOT NULL CHECK (status IN ('PASS','FAIL','RED')),
  PRIMARY KEY (run_id, check_name)
);
CREATE TABLE IF NOT EXISTS section_dep (
  section_id TEXT NOT NULL,
  section_path TEXT NOT NULL,
  code_path TEXT NOT NULL,
  code_sha TEXT,
  stamped_at TEXT,
  PRIMARY KEY (section_id, code_path)
);
CREATE TABLE IF NOT EXISTS stale_section (
  section_id TEXT PRIMARY KEY,
  section_path TEXT NOT NULL,
  reason TEXT NOT NULL,        -- code_changed | expired | flag
  evidence TEXT,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_section_dep_code ON section_dep(code_path);
"""


class MemError(Exception):
    def __init__(self, code, message, route=None, exit_code=1):
        super().__init__(message)
        self.code, self.message, self.route, self.exit_code = code, message, route, exit_code


CLAUDE_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")


def resolve_role(default="agent"):
    """解析角色；Claude 会话内只允许 agent，防止 settings.local 覆盖成 human/curator。"""
    role = os.environ.get("MEMCTL_ROLE", default)
    if role != "agent" and any(os.environ.get(k) for k in CLAUDE_MARKERS):
        raise MemError(
            "role_denied",
            f"Claude 会话内不能使用 {role} 角色：只允许 agent。"
            "人工操作请在独立终端 export MEMCTL_ROLE=human 后执行。",
        )
    return role


def find_root(start=None) -> Path:
    env = os.environ.get("MEMCTL_ROOT")
    if env:
        return Path(env).resolve()
    p = Path(start or os.getcwd()).resolve()
    for d in [p, *p.parents]:
        if (d / CONFIG_REL).exists():
            return d
    raise MemError("no_root", f"找不到 {CONFIG_REL}：请在项目内运行，或设置 MEMCTL_ROOT")


def load_config(root: Path) -> dict:
    return json.loads((root / CONFIG_REL).read_text(encoding="utf-8"))


def today() -> str:
    return date.today().isoformat()


_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def age_days(date_str):
    """距今天数。日期必须为 YYYY-MM-DD，否则抛 MemError（不再返回 None）。"""
    s = date_str if isinstance(date_str, str) else ""
    if not _DATE_RE.fullmatch(s):
        raise MemError("bad_date", f"日期必须为 YYYY-MM-DD，实际为 {date_str!r}")
    try:
        d = datetime.date.fromisoformat(s)
    except ValueError:
        raise MemError("bad_date", f"日期不合法：{s}") from None
    return (datetime.date.today() - d).days


def to_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ulid() -> str:
    """26 位 ULID（48 位时间 + 80 位随机），Crockford Base32。"""
    t = int(time.time() * 1000)
    r = secrets.randbits(80)
    ts = "".join(_ALPHA[(t >> (5 * i)) & 31] for i in range(9, -1, -1))
    rs = "".join(_ALPHA[(r >> (5 * i)) & 31] for i in range(15, -1, -1))
    return ts + rs


def parse_doc(text: str):
    m = _FM.match(text)
    if not m:
        return {}, text
    fm = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line[:1].isspace():
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip().strip('"')
    return fm, text[m.end():]


def dump_doc(fm: dict, body: str) -> str:
    head = "\n".join(f"{k}: {v}" for k, v in fm.items())
    return f"---\n{head}\n---\n\n" + body.lstrip("\n")


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def connect(root: Path, cfg: dict) -> sqlite3.Connection:
    db = root / cfg["db"]
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db), timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=10000")
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con


def git(root: Path, *args):
    try:
        r = subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True)
    except FileNotFoundError:
        return None
    return r.stdout.rstrip("\n") if r.returncode == 0 else None


def iter_files(root: Path, cfg: dict, names=None):
    for name in names or [cfg["roots"][z] for z in ZONES]:
        base = root / name
        if base.is_dir():
            for p in sorted(base.rglob("*.md")):
                if not p.name.startswith(".tmp-"):
                    yield p.relative_to(root).as_posix()
