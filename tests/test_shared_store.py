"""跨 worktree 共享库测试：两个 worktree 共用同一个 git common dir，即同一个 shared.db。"""
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from memctl import fixtures
from memctl.core import load_config, today, ulid
from memctl.shared import connect_shared, shared_db_path
from memctl.write import checkout, release, write_entry

ROOT = Path(__file__).resolve().parents[1]
REL = "memory/pref.shared-test.md"
ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


def sh(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def make_repo(base):
    main = Path(base) / "main"
    main.mkdir()
    sh(main, "init", "-q", "-b", "main")
    sh(main, "config", "user.name", "tester")
    sh(main, "config", "user.email", "tester@example.invalid")
    (main / ".mem").mkdir()
    (main / "memory").mkdir()
    shutil.copy(ROOT / ".mem" / "config.json", main / ".mem" / "config.json")
    (main / "memory" / ".keep").write_text("", encoding="utf-8")
    sh(main, "add", "-A")
    sh(main, "commit", "-q", "-m", "init")
    wa, wb = Path(base) / "wa", Path(base) / "wb"
    sh(main, "worktree", "add", "-q", "-b", "agent/a", str(wa))
    sh(main, "worktree", "add", "-q", "-b", "agent/b", str(wb))
    return main, wa, wb


def doc(marker, *, entry_id=ID, verified=None):
    # 显式传 today()，避免默认日期过期被 R6 拒绝
    return fixtures.doc(id=entry_id, body=f"{marker} {fixtures.LONG}",
                        verified_at=verified or today())


class SharedStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.main, self.wa, self.wb = make_repo(self._tmp.name)
        self.cfg = load_config(self.main)

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, root, text, actor, rel=REL, **kw):
        return write_entry(root, self.cfg, rel, text, actor=actor, role="agent", **kw)

    def test_shared_db_lives_in_common_git_dir(self):
        p = shared_db_path(self.wa).resolve()
        self.assertEqual(p, shared_db_path(self.main).resolve())
        self.assertNotIn(self.wa.resolve(), p.parents)

    def test_second_creator_gets_conflict_not_overwrite(self):
        r1 = self.write(self.wa, doc("A-v1"), "agent-a")
        self.assertEqual(r1["decision"], "accept")
        self.assertEqual(r1["version"], 1)
        r2 = self.write(self.wb, doc("B-first"), "agent-b", expected_version=0)
        self.assertEqual(r2["decision"], "conflict")
        self.assertEqual(r2["code"], "version_conflict")
        self.assertIn("A-v1", r2["current_text"])

    def test_stale_worktree_reads_latest_from_shared_store(self):
        self.write(self.wa, doc("A-v1"), "agent-a")
        r = self.write(self.wa, doc("A-v2"), "agent-a", expected_version=1)
        self.assertEqual(r["version"], 2)
        # wb 的工作区没有 A-v2，但共享库里已经是 v2
        r2 = self.write(self.wb, doc("B-stale"), "agent-b", expected_version=1)
        self.assertEqual(r2["code"], "version_conflict")
        self.assertEqual(r2["current_version"], 2)
        self.assertIn("A-v2", r2["current_text"])

    def test_update_without_expected_version_is_refused(self):
        self.write(self.wa, doc("A-v1"), "agent-a")
        r = self.write(self.wa, doc("A-v2"), "agent-a")
        self.assertEqual(r["code"], "version_required")

    def test_lease_blocks_other_worktree(self):
        self.write(self.wa, doc("A-v1"), "agent-a")
        self.assertEqual(checkout(self.wa, self.cfg, REL, actor="agent-a")["decision"], "lease")
        r = self.write(self.wb, doc("B"), "agent-b", expected_version=1)
        self.assertEqual(r["code"], "lease_held")
        release(self.wa, self.cfg, REL, actor="agent-a")
        r2 = self.write(self.wb, doc("B"), "agent-b", expected_version=1)
        self.assertEqual(r2["decision"], "accept")

    def test_same_id_on_other_path_is_refused(self):
        self.write(self.wa, doc("A"), "agent-a")
        r = self.write(self.wb, doc("copy"), "agent-b", rel="memory/pref.copy.md")
        self.assertEqual(r["code"], "id_taken")

    def test_idem_key_replays_across_worktrees(self):
        key = "K" + ulid()
        r1 = self.write(self.wa, doc("A"), "agent-a", idem_key=key)
        r2 = self.write(self.wb, doc("B"), "agent-b", idem_key=key)
        self.assertEqual(r1["version"], 1)
        self.assertTrue(r2.get("idempotent_replay"))
        self.assertEqual(r2["version"], 1)

    def test_concurrent_same_idem_key_writes_once(self):
        key = "K" + ulid()
        results, errors = [], []

        def worker(i):
            root = self.wa if i % 2 == 0 else self.wb
            try:
                results.append(write_entry(root, self.cfg, REL, doc(f"T{i}"),
                                           actor=f"agent-{i}", role="agent", idem_key=key))
            except Exception as e:  # 记录，最后统一断言
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        fresh = [r for r in results if not r.get("idempotent_replay")]
        self.assertEqual(len(fresh), 1)
        self.assertTrue(all(r["version"] == 1 for r in results))

    def test_concurrent_distinct_creates_no_db_locked(self):
        results, errors = [], []

        def worker(i):
            root = self.wa if i % 2 else self.wb
            try:
                results.append(write_entry(
                    root, self.cfg, f"memory/pref.load-{i:02d}.md",
                    fixtures.doc(id=ulid(), body=f"L{i} {fixtures.LONG}", verified_at=today()),
                    actor=f"agent-{i}", role="agent"))
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertTrue(all(r["decision"] == "accept" for r in results))
        con = connect_shared(self.main)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM entry_head").fetchone()[0], 12)
        finally:
            con.close()

    def test_rejection_leaves_no_lock_and_is_logged(self):
        r = self.write(self.wa, doc("old", verified="2020-01-01"), "agent-a")
        self.assertEqual(r["decision"], "reject")
        raw = sqlite3.connect(str(shared_db_path(self.wa)), timeout=1, isolation_level=None)
        try:
            raw.execute("BEGIN IMMEDIATE")   # 若锁未释放，这里会在 1 秒后失败
            raw.execute("ROLLBACK")
        finally:
            raw.close()
        con = connect_shared(self.wa)
        try:
            rows = con.execute("SELECT decision FROM write_log").fetchall()
            self.assertTrue(any(row["decision"] == "reject" for row in rows))
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
