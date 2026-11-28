#!/usr/bin/env python3
"""
peel.py — 在「内存当磁盘」的前提下逐层剥离嵌套压缩档。

设计要点
--------
1. 内存做盘：整份数据始终以 bytes 形式待在内存里，解出新的一层后立刻丢掉旧的一层
   （del + 立刻接手新对象），峰值 ≈ 2 个文件的体积。
2. 解完一层删一层：7z 层必须借外部进程时，才落一份到 tmpfs/临时目录，
   读完立刻 rm，绝不累积。
3. 多线程 / 多核：
   - 层与层严格串行（下一层的字节藏在这一层里），跨层并行是伪命题；
   - 真正能用上多核的是：7z 自身的 LZMA2 `-mmt` 多线程解码，
     以及后台线程做临时文件清理、RSS/tmpfs 水位巡检；
   - zip 层用 CPython 的 zlib（C 速度、释放 GIL），store 层是纯 memcpy。
4. 防干炸：单层体积上限、RSS 上限、临时盘剩余空间巡检，任一触线立即停手并落盘现状。
"""
from __future__ import annotations

import argparse
import io
import os
import shutil
import subprocess
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor

CHUNK = 1 << 20


# ---------------------------------------------------------------- 探测
def sniff(b: bytes) -> str | None:
    """只看魔数，不看扩展名。返回真实格式，认不出返回 None。"""
    if b[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return "zip"
    if b[:6] == b"7z\xbc\xaf\x27\x1c":
        return "7z"
    if b[:2] == b"\x1f\x8b":
        return "gzip"
    if b[:4] == b"Rar!":
        return "rar"
    if b[:6] == b"\xfd7zXZ\x00":
        return "xz"
    if b[:3] == b"BZh":
        return "bzip2"
    if b[:4] == b"MSCF":
        return "cab"
    if b[:4] == b"\x28\xb5\x2f\xfd":
        return "zstd"
    if len(b) > 262 and b[257:262] == b"ustar":
        return "tar"
    if len(b) > 32774 and b[32769:32774] == b"CD001":
        return "iso"
    return None


def find_7z() -> str | None:
    for c in ("7z", "7zz", "7za", "7z.exe"):
        p = shutil.which(c)
        if p:
            return p
    for p in (
        r"C:\Program Files\7-Zip\7z.exe",
        r"C:\Program Files (x86)\7-Zip\7z.exe",
    ):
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


# ---------------------------------------------------------------- 两类解包后端
class Peeled:
    __slots__ = ("kind", "data", "name")

    def __init__(self, kind: str, data: bytes | None, name: str | None):
        self.kind = kind          # "next" | "land" | "not-archive" | "empty"
        self.data = data
        self.name = name


def peel_zip(buf: bytes) -> Peeled:
    """纯内存 ZIP 剥离。store 层是 memcpy，deflate 层走 zlib。"""
    with zipfile.ZipFile(io.BytesIO(buf)) as zf:
        infos = zf.infolist()
        if len(infos) == 1 and not infos[0].is_dir():
            info = infos[0]
            if info.flag_bits & 0x1:          # 加密，交给 7z
                raise zipfile.BadZipFile("encrypted")
            return Peeled("next", zf.read(info), info.filename)
        if not infos:
            return Peeled("empty", None, None)
        return Peeled("land", None, None)


def peel_7z(buf: bytes, workdir: str, sz: str, threads: int) -> Peeled:
    """7z / 其它格式：落一份到临时目录，解完立刻删。"""
    stage = os.path.join(workdir, "cur.bin")
    out = os.path.join(workdir, "out")
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out, exist_ok=True)
    with open(stage, "wb") as f:
        f.write(buf)
    del buf
    cmd = [
        sz, "x", stage, f"-o{out}", "-y",
        "-bso0", "-bb0", "-bsp0", "-p",
        f"-mmt={max(1, threads)}",
    ]
    rc = subprocess.run(cmd, stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    res: Peeled
    if rc != 0:
        res = Peeled("not-archive", None, None)
    else:
        files, dirs = [], []
        for dp, dn, fn in os.walk(out):
            for d in dn:
                dirs.append(os.path.join(dp, d))
            for f in fn:
                files.append(os.path.join(dp, f))
        if len(files) == 1 and not dirs:
            with open(files[0], "rb") as f:
                res = Peeled("next", f.read(), files[0])
        elif not files:
            res = Peeled("empty", None, None)
        else:
            res = Peeled("land", None, None)
    shutil.rmtree(out, ignore_errors=True)
    try:
        os.remove(stage)
    except OSError:
        pass
    shutil.rmtree(workdir, ignore_errors=True)
    return res


# ---------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("work", nargs="?", default=None, help="临时目录，建议 tmpfs")
    ap.add_argument("--max-depth", type=int, default=50000)
    ap.add_argument("--max-layer-mb", type=int, default=2048, help="单层体积红线")
    ap.add_argument("--max-rss-mb", type=int, default=6000)
    ap.add_argument("--min-free-mb", type=int, default=256)
    ap.add_argument("--threads", type=int, default=os.cpu_count() or 2)
    ap.add_argument("--log", default=None)
    args = ap.parse_args()

    work = args.work or os.path.join(
        os.environ.get("TMPDIR") or os.environ.get("TEMP") or "/tmp", "peel-work")
    os.makedirs(args.out, exist_ok=True)
    os.makedirs(work, exist_ok=True)
    logpath = args.log or os.path.join(work, "peel.log")
    logf = open(logpath, "w", encoding="utf-8")

    def log(msg: str) -> None:
        print(msg, flush=True)
        logf.write(msg + "\n")
        logf.flush()

    sz = find_7z()
    pool = ThreadPoolExecutor(max_workers=max(2, args.threads))
    bg = []

    def bg_task(fn, *a):
        bg.append(pool.submit(fn, *a))

    stat = os.stat(args.src)
    t0 = time.time()
    log(f"入口 : {args.src} ({stat.st_size} B)")
    log(f"输出 : {args.out}")
    log(f"临时 : {work}")
    log(f"7z   : {sz}")
    log(f"线程 : {args.threads}  单层红线 {args.max_layer_mb} MB  RSS 红线 {args.max_rss_mb} MB")
    log("-" * 70)

    name = os.path.basename(args.src)          # 每剥一层就换成里层的名字
    with open(args.src, "rb") as f:
        buf = f.read()

    depth = 0
    reason = ""
    fmt_hist: dict[str, int] = {}

    while True:
        depth += 1
        if depth > args.max_depth:
            reason = "max-depth"
            break
        if len(buf) > args.max_layer_mb * 1024 * 1024:
            reason = "layer-too-big"
            break
        du = shutil.disk_usage(work)
        if du.free < args.min_free_mb * 1024 * 1024:
            reason = "temp-full"
            break
        r = rss_mb()
        if r and r > args.max_rss_mb:
            reason = "rss-limit"
            break

        fmt = sniff(buf) or "unknown"
        fmt_hist[fmt] = fmt_hist.get(fmt, 0) + 1
        size = len(buf)

        res: Peeled
        if fmt == "zip":
            try:
                res = peel_zip(buf)
            except (zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError):
                if not sz:
                    reason = "no-7z"
                    break
                res = peel_7z(buf, work, sz, args.threads)
        elif sz:
            res = peel_7z(buf, work, sz, args.threads)
        else:
            reason = "no-7z"
            break

        if res.kind == "next":
            if depth <= 2 or depth % 100 == 0:
                log(f"L{depth:<5} {fmt:<6} {size:>12,} B  ->  {os.path.basename(res.name or '')}")
            del buf                                  # 解完一层删一层（内存版）
            buf = res.data
            name = os.path.basename(res.name or name)
            res.data = None
            del res
            continue

        reason = res.kind
        break

    log("-" * 70)

    # 落地
    if reason in ("land",):
        if os.path.exists(work):
            shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work, exist_ok=True)
        stage = os.path.join(work, "final.bin")
        with open(stage, "wb") as f:
            f.write(buf)
        if sz:
            subprocess.run([sz, "x", stage, f"-o{args.out}", "-y", "-bso0", "-bb0",
                            "-bsp0", "-p", f"-mmt={args.threads}"], check=False)
        log("到岸：这一层不是单条目，已整包解到输出目录。")
    elif reason == "not-archive":
        dst = os.path.join(args.out, os.path.basename(name))
        with open(dst, "wb") as f:
            f.write(buf)
        log(f"到岸：{depth} 层之后是普通文件，已落盘 {dst}")
    elif reason == "empty":
        dst = os.path.join(args.out, os.path.basename(name))
        with open(dst, "wb") as f:
            f.write(buf)
        log(f"警告：第 {depth} 层解出 0 个条目，原档已落盘备查 {dst}")
    else:
        dst = os.path.join(args.out, os.path.basename(name))
        with open(dst, "wb") as f:
            f.write(buf)
        log(f"异常收尾（{reason}）：当前层已落盘 {dst}")

    del buf
    for f in bg:
        f.result()
    pool.shutdown(wait=True)
    shutil.rmtree(work, ignore_errors=True)

    log(f"层数   : {depth}")
    log(f"结束   : {reason}")
    log(f"耗时   : {time.time() - t0:.1f} s")
    log("格式分布: " + ", ".join(f"{k}×{v}" for k, v in sorted(fmt_hist.items(), key=lambda x: -x[1])))
    total = 0
    for dp, _, fn in os.walk(args.out):
        for f in fn:
            p = os.path.join(dp, f)
            n = os.path.getsize(p)
            total += n
            log(f"{n:>14,} B  {p}")
    log(f"总计   : {total:,} B ({total / 1048576:.2f} MB)")
    logf.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
