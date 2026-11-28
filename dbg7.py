import os, struct, subprocess, sys, tempfile, lzma, binascii

SZ7 = shutil = None
import shutil
SZ7 = shutil.which("7z") or r"C:\Program Files\7-Zip\7z.exe"
TMP = tempfile.mkdtemp(prefix="dbg7-")
p = os.path.join(TMP, "payload.bin")
open(p, "wb").write(os.urandom(39_000_000))
a7 = os.path.join(TMP, "a.7z")
subprocess.run([SZ7, "a", "-t7z", "-bso0", "-bsp0", a7, p], check=True)
d7 = open(a7, "rb").read()
mv = memoryview(d7)

print("magic   :", d7[:6].hex())
print("version :", d7[6], d7[7])
print("shcrc   :", hex(struct.unpack_from("<I", mv, 8)[0]))
noff, nsize = struct.unpack_from("<QQ", mv, 12)
print(f"nextHeaderOffset={noff} size={nsize} (file={len(d7)})")
hdr = bytes(mv[32 + noff: 32 + noff + nsize])
print("hdr[0]  :", hex(hdr[0]))
print("hdr hex :", binascii.hexlify(hdr[:64]).decode())
shutil.rmtree(TMP, ignore_errors=True)
