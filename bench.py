"""微基准：定位 33k 层剥离里每一层的真实开销来源。
用小体量、可重复的样例，测各条路径单次耗时，不在本机跑全量。
"""
import io, lzma, os, shutil, struct, subprocess, sys, tempfile, time, zipfile, zlib

SZ = 39_000_000
RND = os.urandom(SZ)
SZ7 = shutil.which("7z") or r"C:\Program Files\7-Zip\7z.exe"
TMP = tempfile.mkdtemp(prefix="bench7-")


def t(fn, n=3):
    best = 1e9
    for _ in range(n):
        t0 = time.perf_counter()
        r = fn()
        best = min(best, time.perf_counter() - t0)
    return best * 1000, r  # ms


# ---------- 造样例 ----------
p = os.path.join(TMP, "payload.bin")
open(p, "wb").write(RND)

zstore = os.path.join(TMP, "store.zip")
with zipfile.ZipFile(zstore, "w", zipfile.ZIP_STORED) as z:
    z.write(p, "payload.bin")
zdata = open(zstore, "rb").read()

zdefl = os.path.join(TMP, "defl.zip")
with zipfile.ZipFile(zdefl, "w", zipfile.ZIP_DEFLATED) as z:
    z.write(p, "payload.bin")
zdefldata = open(zdefl, "rb").read()

a7 = os.path.join(TMP, "a.7z")
subprocess.run([SZ7, "a", "-t7z", "-bso0", "-bsp0", a7, p], check=True)
d7 = open(a7, "rb").read()

print(f"payload {SZ/1e6:.1f}MB | zip-store {len(zdata)/1e6:.1f}MB | "
      f"zip-deflate {len(zdefldata)/1e6:.1f}MB | 7z {len(d7)/1e6:.1f}MB")


# ---------- 1. 现状：zipfile + BytesIO ----------
def v_now_zip():
    with zipfile.ZipFile(io.BytesIO(zdata)) as zf:
        i = zf.infolist()[0]
        return zf.read(i)


# ---------- 2. 手写解析 + 零拷贝切片 ----------
def zip_peek(mv):
    m = len(mv)
    for i in range(m - 22, max(m - 70000, -1), -1):
        if mv[i:i + 4] == b"PK\x05\x06":
            cd_off, = struct.unpack_from("<I", mv, i + 16)
            flags, = struct.unpack_from("<H", mv, cd_off + 8)
            method, = struct.unpack_from("<H", mv, cd_off + 10)
            csize, = struct.unpack_from("<I", mv, cd_off + 20)
            lho, = struct.unpack_from("<I", mv, cd_off + 42)
            lfnl, = struct.unpack_from("<H", mv, lho + 26)
            lexl, = struct.unpack_from("<H", mv, lho + 28)
            start = lho + 30 + lfnl + lexl
            return method, flags, csize, start
    raise ValueError("no eocd")


def v_new_zip_slice():
    mv = memoryview(zdata)
    method, flags, csize, start = zip_peek(mv)
    if method == 0:
        return mv[start:start + csize]          # 零拷贝
    return zlib.decompress(mv[start:start + csize], -15)


# ---------- 3. 7z：落 tmpfs 再读回（现状） ----------
def v_7z_tmpfs():
    stage = os.path.join(TMP, "cur.bin")
    out = os.path.join(TMP, "out")
    shutil.rmtree(out, ignore_errors=True); os.makedirs(out)
    open(stage, "wb").write(d7)
    subprocess.run([SZ7, "x", stage, f"-o{out}", "-y", "-bso0", "-bb0", "-bsp0", "-p"],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    f = os.path.join(out, "payload.bin")
    r = open(f, "rb").read()
    shutil.rmtree(out, ignore_errors=True); os.remove(stage)
    return r


# ---------- 4. 7z：管道 -so 直接读回内存 ----------
def v_7z_pipe():
    stage = os.path.join(TMP, "cur2.bin")
    open(stage, "wb").write(d7)
    r = subprocess.run([SZ7, "e", stage, "-so", "-bso0", "-bb0", "-bsp0", "-p"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL).stdout
    os.remove(stage)
    return r


# ---------- 5. 7z：纯 Python 解析头 + lzma 解码 ----------
def _num(buf, i):
    """7z 的变长整数（ReadNumber）"""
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


def _streams_info(buf, i):
    """返回 (packPos, packSizes, folders, unpackSizes)。folders: [(coderId, props)]"""
    pack_pos = 0; pack_sizes = []; folders = []; unpack_sizes = []
    while True:
        t = buf[i]; i += 1
        if t == 0x00:
            break
        if t == 0x06:  # kPackInfo
            pack_pos, i = _num(buf, i)
            n, i = _num(buf, i)
            while buf[i] != 0x00:
                tid = buf[i]; i += 1
                if tid == 0x09:
                    for _ in range(n):
                        v, i = _num(buf, i); pack_sizes.append(v)
                elif tid == 0x0A:  # kCRC
                    i += 1 + (0 if buf[i] == 0 else 4 * n)
                else:
                    raise ValueError(f"packinfo {tid}")
            i += 1
        elif t == 0x07:  # kUnpackInfo
            i += 1  # kFolder
            n, i = _num(buf, i)
            ext = buf[i]; i += 1
            assert ext == 0
            for _ in range(n):
                nc, i = _num(buf, i)
                coders = []
                for _c in range(nc):
                    fl = buf[i]; i += 1
                    idsz = fl & 0x0F
                    cid = bytes(buf[i:i + idsz]); i += idsz
                    props = b""
                    if fl & 0x10:
                        npair, i = _num(buf, i)
                        raise ValueError("complex coder")
                    if fl & 0x20:
                        psz, i = _num(buf, i)
                        props = bytes(buf[i:i + psz]); i += psz
                    coders.append((cid, props))
                if nc > 1:
                    raise ValueError("multi coder")
                folders.append(coders)
            while buf[i] != 0x00:
                tid = buf[i]; i += 1
                if tid == 0x0C:
                    for _ in range(n):
                        v, i = _num(buf, i); unpack_sizes.append(v)
                elif tid == 0x0A:
                    i += 1 + (0 if buf[i] == 0 else 4 * n)
                else:
                    raise ValueError(f"unpackinfo {tid}")
            i += 1
        elif t == 0x08:  # kSubStreamsInfo
            while buf[i] != 0x00:
                tid = buf[i]; i += 1
                if tid == 0x09:
                    n, i = _num(buf, i)
                    for _ in range(n):
                        _, i = _num(buf, i)
                elif tid == 0x0A:      # kCRC
                    i += 1
                    if buf[i - 1]:
                        n = n if 'n' in dir() else 1
                        i += 4 * n
                elif tid == 0x0C:
                    n, i = _num(buf, i)
                    for _ in range(n):
                        _, i = _num(buf, i)
                elif tid == 0x0D:      # kSize
                    n, i = _num(buf, i)
                else:
                    raise ValueError(f"substreams {tid}")
            i += 1
        else:
            raise ValueError(f"streams info {t}")
    return pack_pos, pack_sizes, folders, unpack_sizes


def _lzma2_dict(props):
    b = props[0]
    if b > 40:
        raise ValueError("bad lzma2 props")
    return (2 | (b & 1)) << (b // 2 + 11)


def v_7z_native(mv=None):
    mv = memoryview(d7)
    noff, nsize = struct.unpack_from("<QQ", mv, 12)
    hdr = bytes(mv[32 + noff:32 + noff + nsize])
    if hdr[0] == 0x17:  # kEncodedHeader：头本身被压过
        pack_pos, pack_sizes, folders, unpack_sizes = _streams_info(hdr, 1)
        cid, props = folders[0][0]
        assert cid == b"\x21", cid
        raw = bytes(mv[32 + pack_pos:32 + pack_pos + pack_sizes[0]])
        dec = lzma.LZMADecompressor(format=lzma.FORMAT_RAW,
                                   filters=[{"id": lzma.FILTER_LZMA2, "dict_size": _lzma2_dict(props)}])
        hdr = dec.decompress(raw)
    # kHeader
    i = 1
    assert hdr[0] == 0x01
    pack_pos = 0; pack_sizes = []; folders = []; unpack_sizes = []
    while True:
        t = hdr[i]; i += 1
        if t == 0x04:
            pack_pos, pack_sizes, folders, unpack_sizes = _streams_info(hdr, i)
            # 跳过后面的结构与名字，简单起见重扫
            break
        if t == 0x00:
            break
        raise ValueError(f"header {t}")
    cid, props = folders[0][0]
    raw = bytes(mv[32 + pack_pos:32 + pack_pos + pack_sizes[0]])
    dec = lzma.LZMADecompressor(format=lzma.FORMAT_RAW,
                               filters=[{"id": lzma.FILTER_LZMA2, "dict_size": _lzma2_dict(props)}])
    return dec.decompress(raw)


for name, fn, data in [
    ("现状 zipfile+BytesIO", v_now_zip, None),
    ("新 zip 手解析+零拷贝", v_new_zip_slice, None),
    ("现状 7z→tmpfs→读回", v_7z_tmpfs, None),
    ("新 7z 管道 -so", v_7z_pipe, None),
    ("新 7z 纯 Python + lzma", v_7z_native, None),
]:
    try:
        ms, r = t(fn)
        same = (bytes(r) == RND) if r is not None else False
        print(f"{name:26s} {ms:8.1f} ms   正确={same}")
    except Exception as e:
        print(f"{name:26s} 失败: {type(e).__name__}: {e}")

shutil.rmtree(TMP, ignore_errors=True)
