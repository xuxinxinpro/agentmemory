#!/bin/sh
# memctl 一键部署。幂等：可重复运行。
# 用法：sh scripts/bootstrap.sh          （指定解释器：PYTHON=python3.12 sh scripts/bootstrap.sh）
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

step() { printf '\n== %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

PY="${PYTHON:-python3}"

step "1/6 检查环境"
command -v git >/dev/null 2>&1 || die "需要 git"
command -v "$PY" >/dev/null 2>&1 || die "找不到 $PY，可用 PYTHON=python3.12 指定"
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || die "需要 Python 3.10+"
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "请先 git init"
git rev-parse HEAD >/dev/null 2>&1 || die "请先做一次初始提交（git commit）"

step "2/6 创建虚拟环境并安装 memctl（运行时仅标准库，无第三方依赖）"
[ -d .venv ] || "$PY" -m venv .venv
.venv/bin/python -m pip install -q -e .

step "3/6 启用 git 钩子（core.hooksPath=hooks/git）"
chmod +x hooks/git/pre-commit hooks/git/post-commit scripts/*.sh
git config core.hooksPath hooks/git

step "4/6 创建目录并建立索引"
mkdir -p memory knowledge skills archive reports .mem
[ -f .mem/config.json ] || die "缺少 .mem/config.json"
.venv/bin/python -m memctl reindex
if [ -n "$(ls -A knowledge skills 2>/dev/null)" ]; then
  .venv/bin/python -m memctl knowledge stamp
  echo "已为现有知识章节补记对证基线，请提交 .mem/deps.json"
fi

step "5/6 规则自检（每条规则需有正负样本，且全部通过）"
.venv/bin/python -m memctl audit self-test

step "6/6 完成。接下来："
cat <<'EOF'
  a) 在 CLAUDE.md 里加一行：详见 AGENT_MEMORY.md
  b) 人工提交前执行：export MEMCTL_ROLE=human
  c) 配置每日巡检（见 scripts/curator-run.sh 末尾的 cron 示例）
  d) 在 GitHub 把 release-gate 设为发版必过检查
EOF
