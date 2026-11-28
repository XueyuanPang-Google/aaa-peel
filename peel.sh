#!/usr/bin/env bash
# peel.sh — 递归剥离「扩展名全是骗人」的多层嵌套压缩档
#
#   每层只用 7-Zip 自己嗅探真实格式（不信扩展名），解到一个复用的小目录里：
#     解出恰好 1 个普通文件 → 它就是下一层，删掉上一层，继续
#     解出 0 个 / 多个条目 → 到岸，整包落地到输出目录
#     7z 打不开 → 这层本来就是普通文件，落地收工
#
#   临时目录应指向内存文件系统（tmpfs），峰值只占约 2 个文件大小。
#
# 用法: peel.sh <输入> <输出目录> [临时目录] [最大层数]
#   环境变量: LOGFILE=/path/peel.log
set -uo pipefail

IN=${1:-}
OUT=${2:-}
WORK=${3:-/tmp/peel-work}
MAX=${4:-50000}
LOGFILE=${LOGFILE:-}

if [ -z "$IN" ] || [ -z "$OUT" ]; then
  echo "用法: $0 <输入> <输出目录> [临时目录] [最大层数]" >&2
  exit 64
fi

SZ=$(command -v 7z || command -v 7zz || command -v 7za || true)
if [ -z "$SZ" ]; then
  echo "找不到 7z（apt install p7zip-full / 7zip）" >&2
  exit 127
fi

IN=$(realpath "$IN")
mkdir -p "$OUT" "$WORK"
OUT=$(realpath "$OUT")
WORK=$(realpath "$WORK")
LOG="${LOGFILE:-$WORK/peel.log}"
: >"$LOG"

log() { printf '%s\n' "$*" | tee -a "$LOG"; }

# 用 7z 读文件头，返回它认定的真实格式
type_of() {
  "$SZ" l -slt -p -- "$1" </dev/null 2>/dev/null \
    | awk -F' = ' '/^Type = /{print $2; exit}'
}

t0=$(date +%s)
log "入口 : $IN ($(stat -c%s "$IN") B)"
log "输出 : $OUT"
log "临时 : $WORK  ($(df -h --output=fstype "$WORK" | tail -1), 剩余 $(df -h --output=avail "$WORK" | tail -1))"
log "7z   : $SZ"
log "----------------------------------------------------------------------"

cur="$IN"
depth=0
reason=""
lane=""

while :; do
  depth=$((depth + 1))
  if [ "$depth" -gt "$MAX" ]; then reason=max-depth; break; fi

  size=$(stat -c%s "$cur" 2>/dev/null || echo 0)
  lane="$WORK/lane$((depth % 2))"
  rm -rf "$lane"
  mkdir -p "$lane"

  if ! "$SZ" x "$cur" -o"$lane" -y -bso0 -bb0 -bsp0 -p </dev/null >/dev/null 2>&1; then
    rm -rf "$lane"
    lane=""
    reason=not-archive
    break
  fi

  mapfile -t files < <(find "$lane" -type f -print)
  mapfile -t dirs  < <(find "$lane" -mindepth 1 -type d -print)
  nf=${#files[@]}
  nd=${#dirs[@]}

  if [ "$depth" -le 2 ] || [ $((depth % 100)) -eq 0 ]; then
    log "$(printf 'L%-5d %-6s %12d B  %s' "$depth" "$(type_of "$cur")" "$size" "$(basename "$cur")")"
  fi

  if [ "$nf" -eq 1 ] && [ "$nd" -eq 0 ]; then
    [ "$cur" != "$IN" ] && rm -f "$cur"                       # 删掉已剥过的层
    [ $((depth % 500)) -eq 0 ] && find "$WORK" -mindepth 1 -type d -empty -delete 2>/dev/null
    cur="${files[0]}"
    continue
  fi

  if [ "$nf" -eq 0 ] && [ "$nd" -eq 0 ]; then reason=empty-archive; break; fi

  reason=payload
  break
done

log "----------------------------------------------------------------------"

case "$reason" in
  payload)
    log "到岸：这一层解出 $nf 个文件 / $nd 个目录，真实格式 $(type_of "$cur")"
    shopt -s dotglob nullglob
    mv "$lane"/* "$OUT"/ 2>/dev/null
    shopt -u dotglob nullglob
    ;;
  not-archive|max-depth)
    if [ "$depth" -eq 1 ]; then
      log "入口根本不是压缩档，未做任何事。"
      reason=not-an-archive-input
    else
      log "到岸：$depth 层的 $cur 是普通文件（7z 打不开），已落盘。"
      cp -f "$cur" "$OUT/$(basename "$cur")"
    fi
    ;;
  empty-archive)
    log "警告：这一层解出 0 个条目（可能是空档/截断档），原档已落盘备查。"
    cp -f "$cur" "$OUT/$(basename "$cur")"
    ;;
esac

t1=$(date +%s)
log "层数   : $depth"
log "结束   : $reason"
log "耗时   : $((t1 - t0)) 秒"
log "产物   :"
( cd "$OUT" && find . -type f -printf '%12s  %p\n' | sort -nr | head -30 ) | tee -a "$LOG"
log "总计   : $(find "$OUT" -type f -printf '%s\n' | awk '{s+=$1} END{printf "%d B (%.2f MB)", s, s/1048576}')"

# 把日志带回工作目录，方便 CI 收走
if [ -n "$LOGFILE" ]; then cp -f "$LOG" "$LOGFILE" 2>/dev/null; fi
exit 0
