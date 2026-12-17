#!/usr/bin/env bash
# Single-root incremental sync: OneDrive/知识库 -> /srv/clippings/kb (read-only against OneDrive).
# Designed to run as system user `mdsync` under systemd (md-reader-sync.service).
set -uo pipefail

RCLONE_BIN="${RCLONE_BIN:-/usr/local/bin/rclone}"
RCLONE_CONF="${RCLONE_CONF:-/var/lib/mdreader-sync/rclone.conf}"
REMOTE="${ONEDRIVE_REMOTE:-onedrive}"
REMOTE_PATH="${REMOTE_PATH:-知识库}"
DST_DIR="${DST_DIR:-/srv/clippings/kb}"
STATUS_FILE="${STATUS_FILE:-/var/lib/mdreader-sync/status.json}"
LOCK_FILE="${LOCK_FILE:-/var/lib/mdreader-sync/sync.lock}"
MAX_DELETE="${MAX_DELETE:-300}"

export HTTP_PROXY="${HTTP_PROXY:-http://127.0.0.1:7890}"
export HTTPS_PROXY="${HTTPS_PROXY:-http://127.0.0.1:7890}"
export NO_PROXY="${NO_PROXY:-127.0.0.1,localhost}"

mkdir -p "$DST_DIR" "$(dirname "$STATUS_FILE")" "$(dirname "$LOCK_FILE")"

if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    echo "[$(date '+%F %T')] SKIP: 已有同步任务运行中"
    exit 0
  fi
fi

write_status() {
  local state="$1" started="$2" finished="$3" dur="$4" summary="$5" err="$6"
  local tmp="${STATUS_FILE}.tmp.$$"
  python3 - "$tmp" "$state" "$started" "$finished" "$dur" "$summary" "$err" <<'PY'
import json, sys
tmp, state, started, finished, dur, summary, err = sys.argv[1:8]
obj = {
    "state": state,
    "started_at": int(started),
    "finished_at": int(finished),
    "duration_sec": round(float(dur), 1),
    "summary": summary,
    "error": err,
}
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(obj, f, ensure_ascii=False)
PY
  chmod 0644 "$tmp"
  mv -f "$tmp" "$STATUS_FILE"
}

START_TS=$(date +%s)
PREV_FIN=0
if [ -f "$STATUS_FILE" ]; then
  PREV_FIN=$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(int(d.get("finished_at") or 0))' "$STATUS_FILE" 2>/dev/null || echo 0)
fi

if [ ! -f "$RCLONE_CONF" ]; then
  write_status "error" "$START_TS" "$PREV_FIN" 0 "" "缺少 rclone 配置，尚未完成 OneDrive 授权"
  exit 1
fi

# 远端非空安全探测，防止异常空响应触发本地删除
LSD_OUT=""
if ! LSD_OUT=$("$RCLONE_BIN" lsd "${REMOTE}:${REMOTE_PATH}" --config "$RCLONE_CONF" --contimeout 15s --timeout 20s 2>&1); then
  END_TS=$(date +%s)
  DUR=$((END_TS - START_TS))
  ERR_MSG="远端目录探测失败: $(printf '%s' "$LSD_OUT" | tail -n 3 | tr '\n' ' ')"
  echo "[$(date '+%F %T')] ERROR (${DUR}s): $ERR_MSG" >&2
  write_status "error" "$START_TS" "$PREV_FIN" "$DUR" "" "${ERR_MSG:0:300}"
  exit 1
fi

DIR_COUNT=$(printf '%s\n' "$LSD_OUT" | grep -cE '[0-9]{4}-[0-9]{2}-[0-9]{2}' || true)
if ! printf '%s\n' "$LSD_OUT" | grep -q '00-收件箱' && [ "$DIR_COUNT" -lt 5 ]; then
  END_TS=$(date +%s)
  DUR=$((END_TS - START_TS))
  ERR_MSG="远端目录异常为空（仅见 ${DIR_COUNT} 项），已中止同步防误删"
  echo "[$(date '+%F %T')] ERROR (${DUR}s): $ERR_MSG" >&2
  write_status "error" "$START_TS" "$PREV_FIN" "$DUR" "" "${ERR_MSG:0:300}"
  exit 1
fi

write_status "syncing" "$START_TS" "$PREV_FIN" 0 "正在从 OneDrive 增量同步知识库…" ""

SYNC_ERR=""
SYNC_OUT=""
if ! SYNC_OUT=$("$RCLONE_BIN" sync "${REMOTE}:${REMOTE_PATH}" "$DST_DIR" \
  --config "$RCLONE_CONF" \
  --onedrive-delta --fast-list --size-only \
  --checkers 16 --transfers 8 \
  --retries 3 --low-level-retries 5 \
  --timeout 60s --contimeout 20s \
  --max-size 20M --max-delete "$MAX_DELETE" \
  --filter "- .*/**" --filter "- .*" \
  --filter "- /_索引/**" --filter "- /_维护/**" --filter "- /_旧分类/**" \
  --filter "- /_附属资料/**" --filter "- /待核对/**" \
  --filter "- /AGENTS.md" --filter "- /CLAUDE.md" --filter "- /README.md" \
  --filter "+ *.md" --filter "+ *.MD" \
  --filter "+ *.jpg" --filter "+ *.JPG" \
  --filter "+ *.jpeg" --filter "+ *.JPEG" \
  --filter "+ *.png" --filter "+ *.PNG" \
  --filter "+ *.webp" --filter "+ *.WEBP" \
  --filter "+ *.gif" --filter "+ *.GIF" \
  --filter "+ *.svg" --filter "+ *.SVG" \
  --filter "- *" \
  --stats-one-line --stats 0 2>&1); then
  SYNC_ERR="同步失败: $(printf '%s' "$SYNC_OUT" | tail -n 4 | tr '\n' ' ')"
fi

chmod -R a+rX "$DST_DIR" 2>/dev/null || true

END_TS=$(date +%s)
DUR=$((END_TS - START_TS))

if [ -n "$SYNC_ERR" ]; then
  echo "[$(date '+%F %T')] ERROR (${DUR}s): $SYNC_ERR" >&2
  write_status "error" "$START_TS" "$PREV_FIN" "$DUR" "" "${SYNC_ERR:0:300}"
  exit 1
fi

COUNTS=$(python3 - "$DST_DIR" <<'PY'
import os, sys
root = sys.argv[1]
ignored = {"agents.md", "claude.md", "readme.md", "分类索引.md"}
total = inbox = 0
for dirpath, dirs, files in os.walk(root):
    rel = os.path.relpath(dirpath, root)
    if rel == ".":
        dirs[:] = [d for d in dirs if not d.startswith((".", "_")) and d != "待核对"]
    else:
        dirs[:] = [d for d in dirs if not d.startswith(".")]
    for fn in files:
        if fn.startswith("."):
            continue
        low = fn.lower()
        if not low.endswith(".md") or low in ignored:
            continue
        total += 1
        if rel == "00-收件箱" or rel.startswith("00-收件箱" + os.sep):
            inbox += 1
print(f"{total} {inbox}")
PY
)
TOTAL_N="${COUNTS%% *}"
INBOX_N="${COUNTS##* }"
SUMMARY="知识库 ${TOTAL_N:-0} 篇（收件箱 ${INBOX_N:-0} 篇）· 耗时 ${DUR}s"
echo "[$(date '+%F %T')] OK: $SUMMARY"
write_status "ok" "$START_TS" "$END_TS" "$DUR" "$SUMMARY" ""
