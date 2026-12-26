import argparse, json
from pathlib import Path
ap = argparse.ArgumentParser()
for k in ("--mesh", "--out", "--gpu"):
    ap.add_argument(k)
a = ap.parse_args()
Path(a.out).write_bytes(b"npz")
print(json.dumps({"render_s": 0.1, "views": 16}))
