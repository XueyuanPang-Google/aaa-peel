"""PPMd 解码路线对比：pyppmd 进程内 vs 7z.exe 子进程（落盘再读回）。"""
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time

import pyppmd

sys.path.insert(0, r"E:\DSH Misc\gh-peel")
from peel2 import _decode, _streams_info  # noqa: E402

SZ7 = r"C:\Program Files\7-Zip\7z.exe"
TMP = tempfile.mkdtemp(prefix="ppmd-")
SZ = 16 * 1024 * 1024


def main():
    rnd = os.path.join(TMP, "rand.bin")
    with open(rnd, "wb") as f:
        f.write(os.urandom(SZ))
    arc = os.path.join(TMP, "r.7z")
    t0 = time.perf_counter()
    subprocess.run([SZ7, "a", "-t7z", "-m0=PPMd", "-bso0", "-bsp0", arc, rnd], check=True)
    t_enc = time.perf_counter() - t0
    print(f"载荷 {SZ/1048576:.0f} MB  编码 {t_enc:.1f}s ({SZ/1048576/t_enc:.2f} MB/s)  "
          f"归档 {os.path.getsize(arc)/1048576:.1f} MB")

    # ---- 解析容器，拿到 pack 流与 coder props ----
    mv = memoryview(open(arc, "rb").read())
    noff, nsize = struct.unpack_from("<QQ", mv, 12)
    hdr = mv[32 + noff:32 + noff + nsize]
    if hdr[0] == 0x17:
        pos, sizes, coders = _streams_info(hdr, 1)
        hdr = _decode(mv[32 + pos:32 + pos + sizes[0]], coders[0])
    i = 1
    while hdr[i] != 0x04:
        i += 1
    pos, sizes, coders = _streams_info(hdr, i + 1)
    cid, props = coders[0]
    print(f"coder id = {cid.hex()}  props = {props.hex()}  (order={props[0]}, "
          f"mem={struct.unpack_from('<I', props, 1)[0]})")
    pack = bytes(mv[32 + pos:32 + pos + sizes[0]])

    ref = open(rnd, "rb").read()

    # ---- A: 7z.exe 子进程（落盘再读回）----
    out = os.path.join(TMP, "out")
    stage = os.path.join(TMP, "stage.7z")
    shutil.copyfile(arc, stage)
    t0 = time.perf_counter()
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    subprocess.run([SZ7, "x", stage, f"-o{out}", "-y", "-bso0", "-bb0", "-bsp0", "-p"],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    got_a = open(os.path.join(out, "rand.bin"), "rb").read()
    t_a = time.perf_counter() - t0

    # ---- B: pyppmd 进程内 ----
    order = props[0]
    memsz = struct.unpack_from("<I", props, 1)[0]
    t0 = time.perf_counter()
    dec = pyppmd.Ppmd7Decoder(order, memsz)
    got_b = dec.decode(pack, SZ)
    t_b = time.perf_counter() - t0

    print(f"\nA 7z.exe 子进程 : {t_a:6.2f}s  {SZ/1048576/t_a:5.2f} MB/s  正确={got_a == ref}")
    print(f"B pyppmd 进程内 : {t_b:6.2f}s  {SZ/1048576/t_b:5.2f} MB/s  正确={got_b == ref}")
    print(f"→ 进程内快 {t_a/t_b:.2f}×")
    shutil.rmtree(TMP, ignore_errors=True)


main()
