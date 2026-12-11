# TODO · 01 状态家

> 状态只在这里记，不进 memory/。

## 进行中

- [ ] 2.0 补丁与 2.1–2.13 代码同步落地（修复 1–9）

## 待办

- [ ] `hook.py`：`_rel` 改用 `from pathlib import Path`，不再 `type(root)(raw)`
- [ ] `cli.py`：顶部 `import os`，去掉 `__import__("os")`
- [ ] `hook.guard` 默认角色统一为 agent（决定 3）
- [ ] `write.write_entry` 接入过期拦截（修复 3）
- [ ] `rules.py` 的状态词、单位、占位模式改为读取 `cfg["guard"]`（单一来源）
- [ ] `rules.selftest` 与 `fixtures.py` 合并，去掉 `rules.py` 内的 20 条 `FIXTURES`
- [ ] `audit.py`：「归档越界」行改写（见勘误）
- [ ] `hook.guard(root, cfg, rev=None)`：支持 `--rev`，供 post-commit 兜底（H-2）
- [ ] `BASH_BLOCKS` 增加 `core.hooksPath`（H-3）
- [ ] 对证状态落到 `.mem/deps.json` 并可从 git 重算，否则 CI 门禁读到的是空库（H-1，最高优先级）
- [ ] 决定 `.mem/config.lock` 的用途：实现或删除
- [ ] 门禁文件位置统一（`.github/workflows/` 与 `.ci/` 二选一）
- [ ] 定案警告期：规格 §4.5 建议 3 天，视频主张直接拒绝
- [ ] 补齐 16 条真实检索问题到 `cases.jsonl`
- [ ] 视频后续改进：巡检回看对话记录，发现「读到了却没用对」（待决定）

## 已完成

- [x] 目录结构
- [x] 2.1–2.13 代码初版与 2.0 补丁设计
- [x] 2.14–2.22 钩子、部署、门禁、测试、规则入口
