#!/usr/bin/env bash
# 造一个 N 层嵌套、扩展名随机骗人的测试档
set -eu
SZ=$(command -v 7z || command -v 7zz)
D=${1:-/tmp/nest}
N=${2:-40}
rm -rf "$D"; mkdir -p "$D"; cd "$D"
printf 'hello nested world %s\n' "$(date)" > payload.txt
exts=(iso zip 7z rar tar gz cab)
cur=payload.txt
for i in $(seq 1 "$N"); do
  ext=${exts[$((i % 7))]}
  if [ $((i % 3)) -eq 0 ]; then
    "$SZ" a -t7z -bso0 -bsp0 "wrap$i.7z" "$cur" >/dev/null
    src="wrap$i.7z"
  else
    "$SZ" a -tzip -bso0 -bsp0 "wrap$i.zip" "$cur" >/dev/null
    src="wrap$i.zip"
  fi
  mv -f "$src" "文本$i.$ext"
  if [ "$cur" != payload.txt ]; then rm -f "$cur"; fi
  cur="文本$i.$ext"
done
echo "OUTER=$D/$cur"
echo "SIZE=$(stat -c%s "$cur")"
