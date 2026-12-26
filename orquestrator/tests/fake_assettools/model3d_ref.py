import argparse, json
from pathlib import Path
ap = argparse.ArgumentParser()
for k in ("--prompt", "--out", "--seed", "--gpu"):
    ap.add_argument(k)
a = ap.parse_args()
(Path(a.out) / "ref.png").write_bytes(b"png"); (Path(a.out) / "ref_rgba.png").write_bytes(b"png")
print(json.dumps({"ref_s": 0.1}))
