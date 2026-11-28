import sys, os, traceback
sys.path.insert(0, r"E:\DSH Misc\gh-peel")
from peel2 import seven_single, sniff
d = r"C:\Users\user\AppData\Local\Temp\nest2"
cands = sorted(os.listdir(d))
for f in cands:
    p = os.path.join(d, f)
    if os.path.isdir(p): continue
    mv = memoryview(open(p,"rb").read())
    fmt = sniff(mv)
    if fmt != "7z": continue
    print("file:", f, "len", len(mv))
    try:
        n, data = seven_single(mv)
        print("  OK name=", n, "len", len(data))
    except Exception as e:
        print("  FAIL:", type(e).__name__, e)
        tb = traceback.format_exc().splitlines()
        print("  ", "\n   ".join(tb[-4:]))
    break
