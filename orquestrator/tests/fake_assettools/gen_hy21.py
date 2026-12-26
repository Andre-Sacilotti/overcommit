import argparse, json, time
from pathlib import Path
ap = argparse.ArgumentParser()
for k in ("--image", "--out", "--seed"):
    ap.add_argument(k)
a = ap.parse_args()
time.sleep(1.0)
Path(a.out).write_bytes(b"glb")
print(json.dumps({"gen_s": 1.0}))
