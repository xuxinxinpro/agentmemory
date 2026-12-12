#!/bin/sh
# memctl · Curator 每日巡检（防线三）
# 角色 curator：可删占位纸条、归位归档、写日报；不改业务代码，不改全局文档
# 用法：sh scripts/curator-run.sh            （设 CURATOR_PUSH=1 则顺带 git push）
#
# cron 示例（每天 09:00，与 .mem/config.json 的 curator.schedule 一致）：
#   0 9 * * * cd /path/to/repo && sh scripts/curator-run.sh >> .mem/curator.log 2>&1
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PY="$ROOT/.venv/bin/python"
export MEMCTL_ROLE=curator
export MEMCTL_ACTOR="${MEMCTL_ACTOR:-curator}"
TODAY="$(date +%F)"

echo "== curator 巡检 $TODAY =="

if git remote | grep -q .; then
  git pull --ff-only -q || echo "[warn] 无法快进拉取，按本地状态巡检"
fi

RC=0

echo "-- 规则自检"
"$PY" -m memctl audit self-test || RC=1

echo "-- 全量巡检（自动动作 + 日报）"
"$PY" -m memctl audit full --apply || RC=$?

echo "-- 提交巡检产物"
ZONES="reports memory knowledge skills archive .mem"
git add -A -- $ZONES
LIST="$(mktemp)"
trap 'rm -f "$LIST"' EXIT
git diff --cached --name-only -z -- $ZONES > "$LIST"
if [ ! -s "$LIST" ]; then
  echo "无改动，无需提交"
else
  # 只提交本次巡检涉及的区域，未暂存/暂存了别的路径都不带走
  if xargs -0 git commit -q -m "chore(curator): 每日巡检 $TODAY" -- < "$LIST"; then
    echo "已提交巡检结果"
    if [ "${CURATOR_PUSH:-0}" = "1" ]; then
      git push -q || echo "[warn] push 失败"
    fi
  else
    echo "[error] 巡检产物被守卫拒绝，见上方原因" >&2
    RC=1
  fi
fi

echo "日报：reports/$TODAY.md（退出码 $RC；0 = 全部 PASS）"
exit "$RC"
