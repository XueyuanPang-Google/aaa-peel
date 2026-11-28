import struct, sys
sys.path.insert(0, r"E:\DSH Misc\gh-peel")
from peel2 import _num
p = r"C:\Users\user\AppData\Local\Temp\nest2x\文本39.tar"
mv = memoryview(open(p, "rb").read())
noff, nsize = struct.unpack_from("<QQ", mv, 12)
h = bytes(mv[32+noff:32+noff+nsize])
i = 0
def show(tag):
    print(f"{tag:28s} @{i:3d} bytes={h[i:i+10].hex()}")
show("kHeader"); i+=1
while i < len(h):
    t = h[i]; show(f"type 0x{t:02x}"); i += 1
    if t == 0x00: break
print("---- 手工详解 ----")
print("full:", h.hex())
