# agent-memory（memctl v1.0）

让多个并行工作的 AI 与人共用一个记忆库，且记忆不会越用越脏。

## 适用

- **适用**：同一记忆库同时服务 2 个以上并行干活的 AI 或人，且各自会写记忆。
- **不适用整套闭环**：单人单 AI。只需复制 `AGENT_MEMORY.md` 的「四条规则」，每周手动扫一遍。
- **个人或小团队**：用 Obsidian 加 Claude Code 或其他支持自定义指令的工具即可，不用写程序，今晚就能落实关键几步。

## 它解决什么

- 任务进度写进长期记忆，状态过期后仍被当作事实
- 只增不删，知识库越来越大
- 免检清单让过期内容长期存活
- 同一规则散落多处，互相矛盾
- 占位纸条占满搜索结果

## 三道防线

1. **写入硬拦截**：Claude Code 的 PreToolUse 钩子、`memctl` 命令、git pre-commit 与 post-commit。规则 R1–R8 不通过就不落盘。
2. **逐节对证盖章**：代码变更后，依赖它的章节自动进入待复核（现算，不依赖数据库）。发版门禁检查待复核数是否为 0。
3. **Curator 独立巡检**：每日 09:00 运行，只做确定性动作。日报分母必须等于真实总量。

## 快速开始

```sh
git init
git add -A && git commit -m "chore: 初始化记忆系统"    # bootstrap 需要 HEAD
sh scripts/bootstrap.sh
export MEMCTL_ROLE=human                              # 你在自己的终端里操作前设置
.venv/bin/python -m memctl search "提交信息"
```

## 目录

```
AGENT_MEMORY.md          规则入口（只读给 AI）
TODO.md                  状态家（01）
memory/                  轻量记忆（03）
knowledge/  skills/      长期知识与做法（04）
archive/                 归档，默认不检索（05）
reports/                 每日巡检日报
hooks/git/               pre-commit / post-commit
scripts/                 bootstrap.sh / curator-run.sh
.claude/settings.json    工具层钩子与权限
.github/workflows/       发版门禁
.mem/                    配置与台账（config.json、deps.json、flags.json 等）
memctl/                  程序源码（仅标准库）
tests/                   回归测试
```

## 文档

- 规则：`AGENT_MEMORY.md`
- 使用说明：`docs/使用说明.md`（安装、命令、规则、巡检、排错、迁移）
- 部署方法：`docs/部署方法.md`；已知问题：`docs/勘误.md`
- 运行测试：`python -m unittest discover -s tests -v`

## 许可证

Copyright (C) 2026 xuxinxinpro

本项目按 GNU General Public License v3.0 或更高版本发布，全文见 `LICENSE`。可以商用，但分发衍生作品时须同样以 GPL-3.0 开源。
