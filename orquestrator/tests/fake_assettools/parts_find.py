import argparse, json
from pathlib import Path
ap = argparse.ArgumentParser()
for k in ("--mesh", "--views", "--parts", "--out", "--ref", "--gpu"):
    ap.add_argument(k)
a = ap.parse_args()
out = Path(a.out)
out.mkdir(parents=True, exist_ok=True)
parts = json.loads(Path(a.parts).read_text())
(out / "labels.npz").write_bytes(b"npz")
rep = {"parts": {p["nome"]: {"faces": 10} for p in parts}, "vlm_s": 0.1, "sam_s": 0.1, "peak_gib": 1.0, "total_s": 0.2}
(out / "parts_find.json").write_text(json.dumps(rep))
print(json.dumps(rep))
