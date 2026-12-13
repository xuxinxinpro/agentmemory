#!/bin/sh
# memctl · Curator 每日巡检（防线三）
# 角色 curator：可删占位纸条、归位归档、写日报；不改业务代码，不改全局文档
# 用法：sh scripts/curator-run.sh            （设 CURATOR_PUSH=1 则顺带 git push）
#
# cron 示例（每天 09:00，与 .mem/config.json 的 curator.schedule 一致）：
#   0 9 * * * cd /path/to/repo && sh scripts/curator-run.sh >> .mem/curator.log 2>&1
set -eu

SCRIPT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
COMMON_DIR="$(git -C "$SCRIPT_ROOT" rev-parse --git-common-dir)"
MAIN_ROOT="${MEMCTL_MAIN_ROOT:-$(cd "$(dirname "$COMMON_DIR")" && pwd)}"
CURATOR_ROOT="${MEMCTL_CURATOR_ROOT:-$HOME/agentmemory-agents/curator}"
if [ -e "$CURATOR_ROOT/.git" ]; then
  ROOT="$CURATOR_ROOT"
else
  ROOT="$MAIN_ROOT"
fi
cd "$ROOT"

PY="$ROOT/.venv/bin/python"
export MEMCTL_ROLE=curator
export MEMCTL_ACTOR="${MEMCTL_ACTOR:-curator}"
TODAY="$(date +%F)"

echo "== curator 巡检 $TODAY =="

if [ "$ROOT" != "$MAIN_ROOT" ]; then
  echo "-- 切换到 curator/daily 并 rebase main"
  git fetch origin main -q || echo "[warn] 无法 fetch origin main，按本地 main 继续"
  git checkout -q curator/daily 2>/dev/null || git checkout -q -b curator/daily main
  BASE="origin/main"
  git rev-parse --verify -q "$BASE" >/dev/null || BASE="main"
  if ! git rebase -q "$BASE" 2>/dev/null; then
    echo "[error] curator/daily rebase $BASE 失败，巡检中止" >&2
    exit 1
  fi
fi

DIRTY="$(git status --porcelain -- memory knowledge skills archive .mem reports AGENT_MEMORY.md)"
if [ -n "$DIRTY" ]; then
  echo "[error] 巡检负责区域有未提交改动，巡检中止。先提交或清理后再跑：" >&2
  printf '%s\n' "$DIRTY" >&2
  exit 1
fi

if [ "$ROOT" = "$MAIN_ROOT" ] && git remote | grep -q .; then
  git pull --ff-only -q || echo "[warn] 无法快进拉取，按本地状态巡检"
fi

RC=0

echo "-- 规则自检"
"$PY" -m memctl audit self-test || RC=1

echo "-- 全量巡检（自动动作 + 日报）"
"$PY" -m memctl audit full --apply || RC=$?

echo "-- 提交巡检产物"
ZONES=""
for z in reports memory knowledge skills archive .mem; do
  if [ -e "$ROOT/$z" ]; then
    ZONES="$ZONES $z"
  fi
done
[ -n "$ZONES" ] || { echo "[error] 巡检区域都不存在" >&2; exit 1; }
# shellcheck disable=SC2086
git add -A -- $ZONES
LIST="$(mktemp)"
trap 'rm -f "$LIST"' EXIT
# shellcheck disable=SC2086
git diff --cached --name-only -z -- $ZONES > "$LIST"
if [ ! -s "$LIST" ]; then
  echo "无改动，无需提交"
else
  # 只提交本次巡检涉及的区域，未暂存/暂存了别的路径都不带走
  if xargs -0 git commit -q -m "chore(curator): 每日巡检 $TODAY" -- < "$LIST"; then
    echo "已提交巡检结果"
    if [ "$ROOT" != "$MAIN_ROOT" ] && [ "${CURATOR_PUSH:-1}" = "1" ] && git remote | grep -q .; then
      if git push -q -u origin curator/daily; then
        echo "已推送 curator/daily"
        if command -v gh >/dev/null 2>&1; then
          gh pr create --base main --head curator/daily \
            --title "chore(curator): 每日巡检 $TODAY" \
            --body "curator 自动巡检产物；gate 通过后自动合并。" >/dev/null 2>&1 || true
          gh pr merge --auto --squash curator/daily >/dev/null 2>&1 \
            || echo "[warn] gh auto-merge 未开启或失败，请检查 Allow auto-merge"
        else
          echo "[warn] 未安装 gh：分支已推送，请手开 PR；auto-merge 未执行"
        fi
      else
        echo "[warn] push curator/daily 失败"
      fi
    elif [ "${CURATOR_PUSH:-0}" = "1" ]; then
      git push -q || echo "[warn] push 失败"
    fi
  else
    echo "[error] 巡检产物被守卫拒绝，见上方原因" >&2
    RC=1
  fi
fi

echo "日报：reports/$TODAY.md（退出码 ${RC}；0 = 全部 PASS）"
exit "$RC"
