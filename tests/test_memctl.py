"""memctl 回归测试（仅标准库）。
运行：python -m unittest discover -s tests -v
发版门禁（release-gate.yml）同样运行本套测试。
"""
import contextlib
import io
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from memctl import audit, cli, core, fixtures, hook, knowledge, rules, search, write  # noqa: E402
from memctl.shared import connect_shared  # noqa: E402


class RuleMatrixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = core.load_config(ROOT)

    def test_fixture_matrix(self):
        """正样本必须命中、负样本必须不命中。"""
        for rule, should, role, rel, text in fixtures.CASES:
            hits = {v["rule"] for v in rules.check(rel, text, self.cfg, role)}
            with self.subTest(rule=rule, rel=rel, should=should):
                self.assertEqual(
                    rule in hits, should,
                    f"{rule} 在 {rel} 上的结果与预期不符，实际命中：{sorted(hits)}",
                )

    def test_each_rule_has_3_positive_and_3_negative(self):
        counts = {r: [0, 0] for r in fixtures.RULES}
        for rule, should, *_ in fixtures.CASES:
            counts[rule][0 if should else 1] += 1
        for rule, (pos, neg) in counts.items():
            with self.subTest(rule=rule):
                self.assertGreaterEqual(pos, 3, f"{rule} 正样本不足 3")
                self.assertGreaterEqual(neg, 3, f"{rule} 负样本不足 3")

    def test_every_rule_has_a_route(self):
        for rule in fixtures.RULES:
            route = rules.ROUTES[rule]
            with self.subTest(rule=rule):
                self.assertIsInstance(route, dict)
                for key in ("correct_home", "action", "retry_hint"):
                    self.assertTrue(route.get(key), f"{rule} 缺少 {key}")

    def test_legacy_selftest_clean(self):
        _, failures = rules.selftest(self.cfg)
        self.assertEqual(failures, [])


class ConfigLockTests(unittest.TestCase):
    """锁定已确定的决定，防止无意改动。"""

    @classmethod
    def setUpClass(cls):
        cls.cfg = core.load_config(ROOT)

    def test_policy_ttl_is_90(self):  # 决定 1
        self.assertEqual(self.cfg["guard"]["ttl_days"]["policy"], 90)

    def test_lease_default_is_60(self):
        self.assertEqual(write._lease_seconds({}), 60)
        self.assertEqual(write._lease_seconds(self.cfg), 60)

    def test_max_bytes_is_4000(self):
        self.assertEqual(self.cfg["guard"]["max_bytes"], 4000)


class CoreTests(unittest.TestCase):
    def test_parse_dump_roundtrip(self):
        text = core.dump_doc({"id": "X1", "verified_at": "2026-01-10"}, "正文\n")
        fm, body = core.parse_doc(text)
        self.assertEqual(fm["id"], "X1")
        self.assertIn("正文", body)

    def test_no_frontmatter_returns_empty_dict(self):
        self.assertEqual(core.parse_doc("只有正文"), ({}, "只有正文"))

    def test_age_days_rejects_bad_date(self):
        with self.assertRaises(core.MemError):
            core.age_days("2026/01/10")
        with self.assertRaises(core.MemError):
            core.age_days("")

    def test_ulid_length(self):
        self.assertEqual(len(core.ulid()), 26)


class SearchTests(unittest.TestCase):
    def test_chinese_bigrams(self):
        toks = search.tokens("提交信息格式")
        self.assertIn("提交", toks)
        self.assertIn("信息", toks)

    def test_ascii_token(self):
        toks = [t.lower() for t in search.tokens("commit 规范")]
        self.assertIn("commit", toks)


class HookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = core.load_config(ROOT)

    def _pre(self, tool, tool_input):
        return hook.pretool({"tool_name": tool, "tool_input": tool_input}, ROOT, self.cfg)

    def test_sed_into_memory_blocked(self):
        code, _ = self._pre("Bash", {"command": "sed -i 's/a/b/' memory/x.md"})
        self.assertNotEqual(code, 0)

    def test_no_verify_blocked(self):
        code, _ = self._pre("Bash", {"command": "git commit --no-verify -m x"})
        self.assertNotEqual(code, 0)

    def test_core_hookspath_blocked(self):
        code, _ = self._pre("Bash", {"command": "git config core.hooksPath /dev/null"})
        self.assertNotEqual(code, 0)

    def test_direct_write_to_memory_blocked(self):
        code, _ = self._pre("Write", {"file_path": str(ROOT / "memory/x.md"), "content": "x"})
        self.assertNotEqual(code, 0)

    def test_ordinary_command_allowed(self):
        code, _ = self._pre("Bash", {"command": "ls -la"})
        self.assertEqual(code, 0)

    def test_commit_dash_n_blocked(self):
        code, _ = self._pre("Bash", {"command": "git commit -n -m x"})
        self.assertNotEqual(code, 0)

    def test_hookspath_via_dash_c_blocked(self):
        code, _ = self._pre("Bash", {"command": "git -c core.hooksPath=/dev/null commit -m x"})
        self.assertNotEqual(code, 0)

    def test_memctl_cli_with_quoted_zone_word_allowed(self):
        code, _ = self._pre("Bash", {"command": ".venv/bin/python -m memctl search 'sed -i 说明'"})
        self.assertEqual(code, 0)


class WriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="memctl-test-"))
        for d in ("memory", "knowledge", "skills", "archive", ".mem"):
            (self.tmp / d).mkdir()
        shutil.copy(ROOT / ".mem" / "config.json", self.tmp / ".mem" / "config.json")
        subprocess.run(["git", "init", "-q"], cwd=self.tmp, check=True)
        self.cfg = core.load_config(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, rel, text, expected_version=None):
        return write.write_entry(
            self.tmp, self.cfg, rel, text,
            actor="test", role="agent",
            expected_version=expected_version,
            idem_key=secrets.token_hex(16),
        )

    @staticmethod
    def _hit(result):
        return {v["rule"] for v in result.get("violations", [])}

    def test_clean_write_accepted(self):
        text = fixtures.doc(body=fixtures.LONG, verified_at=core.today())
        r = self._write("memory/ok.md", text)
        self.assertEqual(r["decision"], "accept", r)

    def test_expired_entry_rejected_R6(self):
        text = fixtures.doc(body=fixtures.LONG, verified_at="2020-01-01", ttl_days=30)
        r = self._write("memory/old.md", text)
        self.assertEqual(r["decision"], "reject", r)
        self.assertIn("R6", self._hit(r))

    def test_status_word_rejected_R2(self):
        text = fixtures.doc(body="本周等验收，" + fixtures.LONG, verified_at=core.today())
        r = self._write("memory/st.md", text)
        self.assertEqual(r["decision"], "reject", r)
        self.assertIn("R2", self._hit(r))

    def test_stale_version_gets_conflict(self):
        text = fixtures.doc(body=fixtures.LONG, verified_at=core.today())
        self._write("memory/cas.md", text)
        r = self._write("memory/cas.md", text, expected_version=99)
        self.assertEqual(r["decision"], "conflict", r)

    def test_archive_rejects_agent(self):
        text = fixtures.doc(body=fixtures.LONG, verified_at=core.today())
        self._write("memory/arch.md", text)
        with self.assertRaises(core.MemError) as cm:
            write.archive_entry(self.tmp, self.cfg, "memory/arch.md",
                                reason="test", role="agent", actor="a")
        self.assertEqual(cm.exception.code, "role_denied")
        self.assertTrue((self.tmp / "memory" / "arch.md").exists())

    def test_archive_allows_curator(self):
        text = fixtures.doc(body=fixtures.LONG, verified_at=core.today())
        self._write("memory/arch.md", text)
        r = write.archive_entry(self.tmp, self.cfg, "memory/arch.md",
                                reason="test", role="curator", actor="curator")
        self.assertEqual(r["decision"], "archived", r)
        self.assertFalse((self.tmp / "memory" / "arch.md").exists())
        self.assertTrue((self.tmp / "archive" / "memory" / "arch.md").exists())
        con = connect_shared(self.tmp)
        try:
            self.assertIsNone(con.execute(
                "SELECT 1 FROM entry_head WHERE path=?", ("memory/arch.md",)).fetchone())
            self.assertIsNone(con.execute(
                "SELECT 1 FROM lease WHERE path=?", ("memory/arch.md",)).fetchone())
            self.assertTrue(con.execute(
                "SELECT 1 FROM write_log WHERE path=? AND decision='archived'",
                ("memory/arch.md",)).fetchone())
        finally:
            con.close()

    def test_remove_clears_shared_head(self):
        text = fixtures.doc(body=fixtures.LONG, verified_at=core.today())
        self._write("memory/rm.md", text)
        write.remove_entry(self.tmp, self.cfg, "memory/rm.md",
                           actor="test", role="agent", reason="test")
        con = connect_shared(self.tmp)
        try:
            self.assertIsNone(con.execute(
                "SELECT 1 FROM entry_head WHERE path=?", ("memory/rm.md",)).fetchone())
            self.assertIsNone(con.execute(
                "SELECT 1 FROM lease WHERE path=?", ("memory/rm.md",)).fetchone())
            self.assertTrue(con.execute(
                "SELECT 1 FROM write_log WHERE path=? AND decision='deleted'",
                ("memory/rm.md",)).fetchone())
        finally:
            con.close()
        r = self._write("memory/rm.md", text)
        self.assertEqual(r["decision"], "accept")
        self.assertEqual(r["version"], 1)

    def test_checkout_conflict_exit_code_is_3(self):
        text = fixtures.doc(body=fixtures.LONG, verified_at=core.today())
        self._write("memory/lease.md", text)
        write.checkout(self.tmp, self.cfg, "memory/lease.md", actor="test")
        with mock.patch.object(core, "find_root", return_value=self.tmp):
            with contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(["checkout", "memory/lease.md", "--actor", "other"])
        self.assertEqual(code, 3)


class RoleTests(unittest.TestCase):
    def test_claude_session_rejects_human_and_curator(self):
        for role in ("human", "curator"):
            with mock.patch.dict(os.environ, {"MEMCTL_ROLE": role, "CLAUDECODE": "1"}, clear=True):
                with self.assertRaises(core.MemError) as cm:
                    core.resolve_role()
            self.assertEqual(cm.exception.code, "role_denied")

    def test_terminal_human_allowed_outside_claude(self):
        with mock.patch.dict(os.environ, {"MEMCTL_ROLE": "human"}, clear=True):
            self.assertEqual(core.resolve_role(), "human")

    def test_pretool_blocks_human_override_in_claude(self):
        cfg = core.load_config(ROOT)
        payload = {"tool_name": "Write",
                   "tool_input": {"file_path": str(ROOT / "README.md"), "content": "x"}}
        with mock.patch.dict(os.environ, {"MEMCTL_ROLE": "human", "CLAUDECODE": "1"}, clear=True):
            code, msg = hook.pretool(payload, ROOT, cfg)
        self.assertEqual(code, 2)
        self.assertIn("Claude 会话内不能使用", msg)


class CliTests(unittest.TestCase):
    def test_idem_key_is_128_bit_hex(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(["idem-key"])
        self.assertEqual(code, 0)
        out = buf.getvalue().strip()
        self.assertEqual(len(out), 32)
        int(out, 16)  # 非十六进制会抛异常


class GuardRevTests(unittest.TestCase):
    """H-2：guard --rev 必须能检查已提交的 HEAD，post-commit 兜底依赖它。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="memctl-guard-"))
        (self.tmp / "memory").mkdir()
        (self.tmp / ".mem").mkdir()
        shutil.copy(ROOT / ".mem" / "config.json", self.tmp / ".mem" / "config.json")
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        (self.tmp / "README.txt").write_text("seed\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "seed")
        self.cfg = core.load_config(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.tmp, check=True, capture_output=True)

    def _commit_memory(self, body, msg):
        (self.tmp / "memory" / "t.md").write_text(
            fixtures.doc(body=body, verified_at=core.today()), encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--no-verify", "-m", msg)

    def test_violating_head_detected(self):
        self._commit_memory("本周等验收，" + fixtures.LONG, "bad")
        with mock.patch.dict(os.environ, {"MEMCTL_ROLE": "agent"}):
            self.assertEqual(hook.guard(self.tmp, self.cfg, rev="HEAD"), 1)

    def test_clean_head_passes(self):
        self._commit_memory(fixtures.LONG, "good")
        with mock.patch.dict(os.environ, {"MEMCTL_ROLE": "agent"}):
            self.assertEqual(hook.guard(self.tmp, self.cfg, rev="HEAD"), 0)


class RegressionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1]
        self.cfg = core.load_config(self.root)

    def _pre(self, tool, path, role, **extra):
        ti = {"file_path": str(self.root / path), **extra}
        with mock.patch.dict(os.environ, {"MEMCTL_ROLE": role}):
            return hook.pretool({"tool_name": tool, "tool_input": ti}, self.root, self.cfg)[0]

    def test_selfcheck_denominator_is_48(self):
        total, failures = audit.selfcheck(self.cfg)
        self.assertEqual(total, len(fixtures.CASES))
        self.assertEqual(total, 48)
        self.assertEqual(failures, [])

    def test_sections_keys_are_stable(self):
        text = "# T\n\n<!-- mem:section id=sec_a deps=x.py verified_at=2026-01-10 -->\n## 一\n正文\n\n## 二\n无头\n"
        _, secs = knowledge.sections(text)
        self.assertEqual(len(secs), 2)
        for s in secs:
            for k in ("id", "title", "heading", "attrs", "deps", "verified_at", "start", "end", "hdr"):
                self.assertIn(k, s)
        self.assertEqual(secs[0]["id"], "sec_a")
        self.assertEqual(secs[0]["deps"], ["x.py"])
        self.assertIsNone(secs[1]["id"])

    def test_search_does_not_crash_on_sections(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "knowledge").mkdir()
            (root / "knowledge" / "k.md").write_text(
                "<!-- mem:section id=sec_a verified_at=2026-01-10 -->\n## 提交规范\n提交信息用中文。\n",
                encoding="utf-8")
            self.assertIsInstance(search.search(root, self.cfg, "提交信息", k=3), list)

    def test_annotate_single_file_returns_ids(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=td, check=True)
            (root / "knowledge").mkdir()
            doc = root / "knowledge" / "k.md"
            doc.write_text("# 总览\n\n## 提交规范\n提交信息用中文。\n", encoding="utf-8")
            ids = knowledge.annotate(root, "knowledge/k.md", code_root=".")
            self.assertEqual(len(ids), 1)
            self.assertIn("mem:section id=sec_", doc.read_text(encoding="utf-8"))

    def test_file_tools_cannot_touch_control_plane_for_agent(self):
        self.assertEqual(self._pre("Write", ".mem/deps.json", "agent", content="{}"), 2)
        self.assertEqual(self._pre("Edit", ".mem/flags.json", "agent"), 2)
        self.assertEqual(self._pre("MultiEdit", "hooks/git/pre-commit", "agent"), 2)
        self.assertEqual(self._pre("Write", "AGENT_MEMORY.md", "agent", content="x"), 2)
        self.assertEqual(self._pre("Write", "memory/x.md", "agent", content="x"), 2)

    def test_human_may_edit_control_plane_via_tool(self):
        self.assertEqual(self._pre("Write", ".mem/deps.json", "human", content="{}"), 0)


if __name__ == "__main__":
    unittest.main()
