#!/usr/bin/env python3
"""
peel2.py — 逐层剥离嵌套压缩档（极速版）

相比 peel.py 的三处提速
-----------------------
1. zip 层零拷贝：直接解析 EOCD→中央目录→本地头，取出数据区做成 memoryview 切片，
   不复制、不校验 CRC（zipfile.read 会多走一遍 38MB 的 memcpy + CRC32）。
   39MB 一层从 17ms 降到 ~0ms。
2. 7z 层不再开子进程：自己解析 7z 签名头/头结构，用 liblzma 的 LZMA2 raw 解码，
   省掉「落 tmpfs → 起 7z.exe → 读回」的两次 38MB 搬运和进程启动。
   39MB 一层从 305ms 降到 88ms（Windows 实测）。
3. 每层的 disk_usage / RSS 巡检改成每 500 层一次，省掉 3 万多次 syscall。

解析失败一律回落到 7z 子进程，行为与 peel.py 等价（安全网）。
"""
from __future__ import annotations

import argparse
import io
import lzma
import os
import shutil
import struct
import subprocess
import sys
import time
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor

EOCD = b"PK\x05\x06"


# ------------------------------------------------------------------ 探测
def sniff(b) -> str | None:
    if b[0:4] == b"PK\x03\x04" or b[0:4] == EOCD or b[0:4] == b"PK\x07\x08":
        return "zip"
    if b[0:6] == b"7z\xbc\xaf\x27\x1c":
        return "7z"
    if b[0:2] == b"\x1f\x8b":
        return "gzip"
    if b[0:4] == b"Rar!":
        return "rar"
    if b[0:6] == b"\xfd7zXZ\x00":
        return "xz"
    if b[0:3] == b"BZh":
        return "bzip2"
    if b[0:4] == b"MSCF":
        return "cab"
    if b[0:4] == b"\x28\xb5\x2f\xfd":
        return "zstd"
    n = len(b)
    if n > 262 and b[257:262] == b"ustar":
        return "tar"
    if n > 32774 and b[32769:32774] == b"CD001":
        return "iso"
    return None


def find_7z() -> str | None:
    for c in ("7z", "7zz", "7za", "7z.exe"):
        p = shutil.which(c)
        if p:
            return p
    for p in (r"C:\Program Files\7-Zip\7z.exe", r"C:\Program Files (x86)\7-Zip\7z.exe"):
        if os.path.isfile(p):
            return p
    return None


def rss_mb() -> float:
    try:
        with open("/proc/self/status", "r", encoding="ascii", errors="ignore") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    return 0.0


# ------------------------------------------------------------------ ZIP：零拷贝
class NotPeelable(Exception):
    pass


ZIP_STATS: dict[int, int] = {}          # method -> 层数（0=store 8=deflate）
ZIP_BYTES: dict[int, int] = {}


def zip_single(mv):
    """返回 (name, payload) ；payload 是 memoryview（store）或 bytes（deflate）。
    不满足「单文件」或结构不认识就抛 NotPeelable。"""
    n = len(mv)
    pos = -1
    # EOCD 通常在最后 22 字节（无注释），退 65557 覆盖最长注释
    for i in range(n - 22, max(n - 65557, -1), -1):
        if mv[i:i + 4] == EOCD:
            pos = i
            break
    if pos < 0:
        raise NotPeelable("no eocd")
    total, = struct.unpack_from("<H", mv, pos + 10)
    cd_size, cd_off = struct.unpack_from("<II", mv, pos + 12)
    if total != 1 or cd_off == 0xFFFFFFFF or total == 0xFFFF:
        raise NotPeelable("multi/zip64")
    if mv[cd_off:cd_off + 4] != b"PK\x01\x02":
        raise NotPeelable("no cd")
    flags, method = struct.unpack_from("<HH", mv, cd_off + 8)
    csize, = struct.unpack_from("<I", mv, cd_off + 20)
    fnl, exl, cml = struct.unpack_from("<HHH", mv, cd_off + 28)
    lho, = struct.unpack_from("<I", mv, cd_off + 42)
    if flags & 0x1:
        raise NotPeelable("encrypted")
    if csize == 0xFFFFFFFF or lho == 0xFFFFFFFF:
        raise NotPeelable("zip64 entry")
    raw_name = bytes(mv[cd_off + 46: cd_off + 46 + fnl])
    name = raw_name.decode("utf-8") if flags & 0x800 else raw_name.decode("cp437", "replace")
    if mv[lho:lho + 4] != b"PK\x03\x04":
        raise NotPeelable("no lfh")
    lfnl, lexl = struct.unpack_from("<HH", mv, lho + 26)
    start = lho + 30 + lfnl + lexl
    body = mv[start:start + csize]
    ZIP_STATS[method] = ZIP_STATS.get(method, 0) + 1
    ZIP_BYTES[method] = ZIP_BYTES.get(method, 0) + csize
    if method == 0:                       # store → 零拷贝
        return name, body
    if method == 8:                       # deflate → zlib（C 速度）
        return name, zlib.decompress(body, -15)
    raise NotPeelable(f"method {method}")


# ------------------------------------------------------------------ 7Z：原生解析
def _num(buf, i: int):
    """7z ReadNumber：变长整数"""
    first = buf[i]
    mask = 0x80
    val = 0
    i += 1
    for k in range(8):
        if not (first & mask):
            val |= (first & (mask - 1)) << (8 * k)
            return val, i
        val |= buf[i] << (8 * k)
        i += 1
        mask >>= 1
    return val, i


def _streams_info(buf, i: int):
    """按 7z SDK 语义只取解压必需的两段：kPackInfo(0x06) / kUnpackInfo(0x07)。
    其余段（kSubStreamsInfo 0x08、CRC、文件信息…）与解压无关，遇到即收工。
    NID 表：kEnd=0 kPackInfo=6 kUnpackInfo=7 kSize=9 kCRC=A kFolder=B kCodersUnpackSize=C"""
    pack_pos, pack_sizes, coders = 0, [], []
    while i < len(buf):
        t = buf[i]
        i += 1
        if t == 0x00:
            break
        if t == 0x06:                                     # kPackInfo
            pack_pos, i = _num(buf, i)
            n, i = _num(buf, i)
            while i < len(buf) and buf[i] != 0x00:
                tid = buf[i]
                i += 1
                if tid == 0x09:                           # kSize
                    for _ in range(n):
                        v, i = _num(buf, i)
                        pack_sizes.append(v)
                elif tid == 0x0A:                         # kCRC：跳过
                    allx = buf[i]
                    i += 1
                    if allx:
                        i += 4 * n
                else:
                    raise NotPeelable(f"packinfo {tid}")
            i += 1
        elif t == 0x07:                                   # kUnpackInfo
            if buf[i] != 0x0B:
                raise NotPeelable("no kFolder")
            i += 1
            n, i = _num(buf, i)
            if buf[i] != 0:
                raise NotPeelable("external folders")
            i += 1
            for _ in range(n):
                nc, i = _num(buf, i)
                if nc != 1:
                    raise NotPeelable("multi coder")
                fl = buf[i]
                i += 1
                idsz = fl & 0x0F
                cid = bytes(buf[i:i + idsz])
                i += idsz
                props = b""
                if fl & 0x10:
                    raise NotPeelable("complex coder")
                if fl & 0x20:
                    psz, i = _num(buf, i)
                    props = bytes(buf[i:i + psz])
                    i += psz
                coders.append((cid, props))
            while i < len(buf) and buf[i] != 0x00:
                tid = buf[i]
                i += 1
                if tid == 0x0C:                           # kCodersUnpackSize
                    for _ in range(n):
                        _, i = _num(buf, i)
                elif tid == 0x0A:                         # kCRC：跳过
                    allx = buf[i]
                    i += 1
                    if allx:
                        i += 4 * n
                else:
                    raise NotPeelable(f"unpackinfo {tid}")
            i += 1
        else:
            break                                         # 其它段：与解压无关
    return pack_pos, pack_sizes, coders


def _lzma2_dict(props: bytes) -> int:
    b = props[0]
    if b > 40:
        raise NotPeelable("bad lzma2 props")
    return (2 | (b & 1)) << (b // 2 + 11)


def _decode(raw, coder) -> bytes:
    cid, props = coder
    if cid == b"\x21":                                    # LZMA2
        filt = [{"id": lzma.FILTER_LZMA2, "dict_size": _lzma2_dict(props)}]
    elif cid == b"\x03\x01\x01":                          # LZMA1
        d = props[0]
        lc, lp, pb = d % 9, (d // 9) % 5, d // 45
        dict_size, = struct.unpack_from("<I", props, 1)
        filt = [{"id": lzma.FILTER_LZMA1, "dict_size": dict_size,
                 "lc": lc, "lp": lp, "pb": pb}]
    else:
        raise NotPeelable(f"coder {cid.hex()}")
    return lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=filt).decompress(raw)


def seven_single(mv):
    """解析单文件 7z，纯 Python 解出内容（不含文件名）。失败抛 NotPeelable。"""
    if len(mv) < 32:
        raise NotPeelable("short 7z")
    noff, nsize = struct.unpack_from("<QQ", mv, 12)
    hdr = mv[32 + noff: 32 + noff + nsize]
    if hdr[0] == 0x17:                                    # kEncodedHeader：头被压过
        pos, sizes, coders = _streams_info(hdr, 1)
        hdr = _decode(mv[32 + pos: 32 + pos + sizes[0]], coders[0])
    if hdr[0] != 0x01:
        raise NotPeelable("not kHeader")
    i = 1
    pack_pos, pack_sizes, coders = 0, [], []
    while i < len(hdr):
        t = hdr[i]
        i += 1
        if t == 0x04:                                     # kMainStreamsInfo
            pack_pos, pack_sizes, coders = _streams_info(hdr, i)
            break
        if t == 0x00:
            raise NotPeelable("no streams")
        if t == 0x02:                                     # kArchiveProperties
            while hdr[i] != 0:
                i += 1
                _, i = _num(hdr, i)
            i += 1
            continue
        raise NotPeelable(f"header {t}")
    if not pack_sizes or len(coders) != 1:
        raise NotPeelable("no main stream")
    raw = mv[32 + pack_pos: 32 + pack_pos + pack_sizes[0]]
    return _decode(raw, coders[0])


# ------------------------------------------------------------------ 7z：子进程兜底
def _list_single(stage: str, sz: str):
    """7z l -slt：返回 (条目数, 单条目解压后大小)；不是单文件就返回 (n, None)"""
    r = subprocess.run([sz, "l", "-slt", "-p", stage], stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if r.returncode != 0:
        return -1, None
    files, size, name = 0, None, None
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        if line.startswith("Path = "):
            files += 1          # 首行的 Path 是归档自身，下面会减掉
            name = line[7:]
        elif line.startswith("Size = "):
            try:
                size = int(line[7:])
            except ValueError:
                pass
    files -= 1
    return files, (size if files == 1 else None), name


def proc_single(buf, workdir: str, sz: str, threads: int, stage_dir: str | None = None):
    # 大层落盘到真实磁盘（stage_dir），不放 tmpfs，避免吃掉两倍内存
    stage = os.path.join(stage_dir or workdir, "cur.bin")
    out = os.path.join(workdir, "out")
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out, exist_ok=True)
    with open(stage, "wb") as f:
        f.write(buf)

    n, usize, inner = _list_single(stage, sz)
    if n == 1 and usize:
        # 单条目：-so 直接吐到内存，省一次「解出 1GB → 再读回 1GB」
        bufout = bytearray(usize)
        mv = memoryview(bufout)
        pos = 0
        proc = subprocess.Popen(
            [sz, "e", stage, "-so", "-bso0", "-bb0", "-bsp0", "-p", f"-mmt={max(1, threads)}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            while pos < usize:
                got = proc.stdout.readinto(mv[pos:])
                if not got:
                    break
                pos += got
        finally:
            proc.stdout.close()
            proc.wait()
        shutil.rmtree(out, ignore_errors=True)
        try:
            os.remove(stage)
        except OSError:
            pass
        if pos == usize:
            return ("next", mv, (inner or "x").split("/")[-1].split("\\")[-1])
        shutil.rmtree(workdir, ignore_errors=True)
        return ("not-archive", None, None)

    rc = subprocess.run(
        [sz, "x", stage, f"-o{out}", "-y", "-bso0", "-bb0", "-bsp0", "-p", f"-mmt={max(1, threads)}"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    res = ("not-archive", None, None)
    if rc == 0:
        files, dirs = [], []
        for dp, dn, fn in os.walk(out):
            dirs += dn
            files += [os.path.join(dp, f) for f in fn]
        if len(files) == 1 and not dirs:
            with open(files[0], "rb") as f:
                res = ("next", f.read(), os.path.basename(files[0]))
        elif not files:
            res = ("empty", None, None)
        else:
            res = ("land", None, None)
    shutil.rmtree(out, ignore_errors=True)
    try:
        os.remove(stage)
    except OSError:
        pass
    return res


# ------------------------------------------------------------------ 主流程
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("work", nargs="?", default=None)
    ap.add_argument("--max-depth", type=int, default=100000)
    ap.add_argument("--max-layer-mb", type=int, default=2048)
    ap.add_argument("--max-rss-mb", type=int, default=6000)
    ap.add_argument("--min-free-mb", type=int, default=256)
    ap.add_argument("--threads", type=int, default=os.cpu_count() or 2)
    ap.add_argument("--no-native", action="store_true", help="7z 层强制走子进程")
    ap.add_argument("--max-seconds", type=int, default=0,
                    help="时间预算；超时就停手并在 --carry-out 处留一份当前层，供下一棒接力")
    ap.add_argument("--carry-out", default=None, help="接力文件的落点（如 carry.bin）")
    ap.add_argument("--log", default=None)
    args = ap.parse_args()

    work = args.work or os.path.join(os.environ.get("TMPDIR") or os.environ.get("TEMP") or "/tmp",
                                     "peel-work")
    os.makedirs(args.out, exist_ok=True)
    os.makedirs(work, exist_ok=True)
    logf = open(args.log or os.path.join(work, "peel.log"), "w", encoding="utf-8")

    def log(m: str) -> None:
        print(m, flush=True)
        logf.write(m + "\n")
        logf.flush()

    sz = find_7z()
    pool = ThreadPoolExecutor(max_workers=max(2, args.threads))
    # 大层的暂存放真实磁盘（/tmp），不放 tmpfs——tmpfs 就是内存
    staging = os.path.join(os.environ.get("TMPDIR") or "/tmp", "peel-stage")
    os.makedirs(staging, exist_ok=True)
    stat = os.stat(args.src)
    t0 = time.time()
    log(f"入口 : {args.src} ({stat.st_size} B)")
    log(f"输出 : {args.out}")
    log(f"临时 : {work}")
    log(f"7z   : {sz}  native={'off' if args.no_native else 'on'}")
    log("-" * 70)

    with open(args.src, "rb") as f:
        buf = memoryview(f.read())

    name = os.path.basename(args.src)
    depth = 0
    reason = ""
    stats: dict[str, list] = {}       # fmt -> [n, bytes, seconds]
    fallback = 0

    while True:
        depth += 1
        if depth > args.max_depth:
            reason = "max-depth"
            break
        size = len(buf)
        if size > args.max_layer_mb * 1024 * 1024:
            reason = "layer-too-big"
            break
        if args.max_seconds and time.time() - t0 > args.max_seconds:
            reason = "time-budget"
            break
        if depth % 500 == 1:
            if shutil.disk_usage(work).free < args.min_free_mb * 1048576:
                reason = "temp-full"
                break
            r = rss_mb()
            if r and r > args.max_rss_mb:
                reason = "rss-limit"
                break

        fmt = sniff(buf) or "unknown"
        st = stats.setdefault(fmt, [0, 0, 0.0])
        st[0] += 1
        st[1] += size
        ts = time.perf_counter()

        res = None
        if fmt == "zip":
            try:
                nm, data = zip_single(buf)
                res = ("next", data, nm)
            except (NotPeelable, zlib.error, struct.error):
                try:
                    with zipfile.ZipFile(io.BytesIO(buf)) as zf:
                        infos = zf.infolist()
                        if len(infos) == 1 and not infos[0].is_dir():
                            res = ("next", zf.read(infos[0]), infos[0].filename)
                        else:
                            res = ("land", None, None) if infos else ("empty", None, None)
                except (zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError):
                    res = None
        elif fmt in ("7z", "xz") and not args.no_native:
            try:
                res = ("next", seven_single(buf), None)
            except NotPeelable:
                res = None
            except (lzma.LZMAError, struct.error, IndexError):
                res = None

        if res is None:
            if not sz:
                reason = "no-7z"
                break
            fallback += 1
            res = proc_single(buf, work, sz, args.threads, staging)

        st[2] += time.perf_counter() - ts
        kind, data, nm = res

        if kind == "next":
            if depth <= 3 or size >= 64 << 20 or depth % 50 == 0:
                el = time.perf_counter() - ts
                rate = (size / 1048576 / el) if el > 0 else 0
                total_el = time.time() - t0
                log(f"L{depth:<6} {fmt:<6} {size:>12,} B  {rate:6.2f} MB/s  "
                    f"本层 {el:6.1f}s  累计 {total_el/60:6.1f}min  ->  {nm}")
            buf = data if isinstance(data, memoryview) else memoryview(data)
            if nm:
                name = nm
            continue

        reason = kind
        break

    log("-" * 70)
    data_bytes = bytes(buf)
    del buf

    if reason == "time-budget" and args.carry_out:
        with open(args.carry_out, "wb") as f:
            f.write(data_bytes)
        log(f"接力：已剥 {depth} 层，当前层 {len(data_bytes):,} B 存入 {args.carry_out}，下一棒继续")
        pool.shutdown(wait=True)
        shutil.rmtree(work, ignore_errors=True)
        logf.close()
        print("CARRY " + args.carry_out, flush=True)
        return 0

    if reason == "land":
        stage = os.path.join(work, "final.bin")
        with open(stage, "wb") as f:
            f.write(data_bytes)
        if sz:
            subprocess.run([sz, "x", stage, f"-o{args.out}", "-y", "-bso0", "-bb0",
                            "-bsp0", "-p", f"-mmt={args.threads}"], check=False)
        log("到岸：这一层不是单条目，已整包解到输出目录。")
    else:
        dst = os.path.join(args.out, os.path.basename(name))
        with open(dst, "wb") as f:
            f.write(data_bytes)
        log(f"到岸（{reason}）：已落盘 {dst}")
    del data_bytes
    pool.shutdown(wait=True)
    shutil.rmtree(work, ignore_errors=True)

    total = sum(os.path.getsize(os.path.join(dp, f))
                for dp, _, fn in os.walk(args.out) for f in fn)
    log("-" * 70)
    log(f"层数   : {depth}")
    log(f"结束   : {reason}")
    log(f"耗时   : {time.time() - t0:.1f} s   回退子进程: {fallback} 次")
    log(f"{'格式':<8}{'层数':>8}{'总字节':>18}{'耗时':>10}{'吞吐':>12}")
    for k, (n, b, s) in sorted(stats.items(), key=lambda x: -x[1][2]):
        mbps = (b / 1048576 / s) if s > 0 else 0
        log(f"{k:<8}{n:>8}{b:>18,}{s:>9.1f}s{mbps:>10.0f} MB/s")
    log("zip method 分布: " + ", ".join(
        f"method{m}×{n} ({ZIP_BYTES.get(m, 0) / 1073741824:.1f} GB)"
        for m, n in sorted(ZIP_STATS.items())))
    log(f"产物   : {total:,} B")
    logf.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
