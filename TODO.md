# TODO · 01 状态家

> 状态只在这里记，不进 memory/。
> 最后核对：2026-12-12，逐项对照当前代码。

## 进行中

- [ ] 阶段 1：用真实业务语料替换当前 20 条旧知识库占位条目（等你给新语料）
- [ ] 阶段 4：等每日 09:00 巡检验报自然累积，2026-12-13 起连续 7 天

## 待办

- [ ] GitHub：开启 `Allow auto-merge`；分支保护勾选 `Include administrators`
- [ ] 09:00 launchd 连续两日成功（2026-12-13 自动 09:00 因工作区脏失败；同日手动巡检成功，仍不计入连续两日；待 12-14、12-15）
- [ ] 视频后续改进：巡检回看对话记录，发现「读到了却没用对」（待决定）

## 已完成

- [x] 目录结构
- [x] 2.1–2.13 代码初版与 2.0 补丁设计
- [x] 2.14–2.22 钩子、部署、门禁、测试、规则入口
- [x] `hook.py`：`_rel` 使用 `pathlib.Path`（`from pathlib import Path`，第 19 行）
- [x] `cli.py`：顶部 `import os`，已无 `__import__("os")`
- [x] `hook.guard` 默认角色统一为 agent（`os.environ.get("MEMCTL_ROLE", "agent")`）
- [x] `cli._role` 默认角色改为 agent；终端人工操作显式 `export MEMCTL_ROLE=human`
- [x] Claude 会话角色覆盖封堵：`core.resolve_role` 只允许 agent，human/curator 一律拒绝
- [x] `archive` 双层角色校验：CLI/write 仅 curator/human，agent 得到 `role_denied`
- [x] `.claude/settings.json` deny 补 `deps.json`、`flags.json`、`tombstones.log`、`journal.log`
- [x] `curator-run.sh` 增加 `git status --porcelain` 预检，脏工作区非零退出
- [x] `.DS_Store` 已 `git rm --cached`（本地文件保留，删除已提交）
- [x] 停掉 8766 原版预览；8766 现运行新版看板，8765 仍是旧进程（需人工停）
- [x] 共享库 `shared.db`：`entry_head` / `lease` / `idem` / `write_log`，跨 worktree 测试 10 项
- [x] 多 Agent worktree 拓扑：main、agent-a、agent-b、curator 已建，独立身份与 .venv
- [x] `curator-run.sh` 预检改为只看 memory / knowledge / skills / archive / .mem / reports / AGENT_MEMORY.md
- [x] `remove` / `archive` 清理 `entry_head` / `lease` 并写 `write_log`；看板与 context 改读共享库
- [x] curator 按六个区域生成路径清单，`git commit -- <路径>` 限定提交
- [x] post-commit 写 `.mem/events.log`（正常提交与撤销各一行，已加入 `.gitignore`）
- [x] `write.write_entry` 接入过期拦截（`rules.expiry_violation`）
- [x] `rules.py` 状态词、单位、占位模式读 `cfg["guard"]`（`_patterns(cfg)`）
- [x] `rules.selftest` 改用 `fixtures.CASES`，`rules.py` 内无 FIXTURES 数据
- [x] `audit.py`「归档越界」：归档时写入 `archived_at`（2026-12-12 修复）
- [x] `hook.guard(root, cfg, rev=None)` 支持 `--rev`，post-commit 兜底
- [x] `BASH_ALWAYS` 已含 `core.hooksPath`
- [x] 对证状态落 `.mem/deps.json`，可从 git 重算
- [x] `.mem/config.lock` 定案删除，代码与文档无引用
- [x] 门禁位置统一到 `.github/workflows/release-gate.yml`（无 `.ci/`）
- [x] 警告期定案：不设，违规当场拒绝
- [x] 16 条真实检索用例，`eval retrieval` 16/16
