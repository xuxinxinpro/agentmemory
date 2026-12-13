#!/bin/sh
# 新建一个 Agent 的独立 worktree，并配置 worktree 级 git 身份。
# 用法：sh scripts/add-agent.sh agent-a [agent/a]
set -eu

NAME="${1:?用法：sh scripts/add-agent.sh <name> [branch]}"
BRANCH="${2:-agent/$NAME}"
MAIN_ROOT="${MEMCTL_MAIN_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"
AGENTS_DIR="${MEMCTL_AGENTS_DIR:-$HOME/agentmemory-agents}"
DEST="$AGENTS_DIR/$NAME"
PYTHON="${PYTHON:-python3}"

[ -e "$DEST" ] && { echo "已存在：$DEST" >&2; exit 1; }

git -C "$MAIN_ROOT" config extensions.worktreeConfig true
mkdir -p "$AGENTS_DIR"
git -C "$MAIN_ROOT" worktree add "$DEST" -b "$BRANCH" main
git -C "$DEST" config --worktree user.name "$NAME"
git -C "$DEST" config --worktree user.email "$NAME@local"

"$PYTHON" -m venv "$DEST/.venv"
"$DEST/.venv/bin/python" -m pip install -q -e "$DEST"

echo "已创建：$DEST"
echo "分支：$BRANCH"
echo "下一步：cd $DEST && export MEMCTL_ACTOR=$NAME MEMCTL_ROLE=agent"
