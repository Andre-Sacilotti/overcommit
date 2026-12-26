"""Falso de tools/assetgen/texture.py: grava os mapas (1x1) e espera --sleep para o teste ver a reserva."""
import argparse, json, time
from pathlib import Path
ap = argparse.ArgumentParser()
for k in ("--prompt", "--out", "--seed", "--gpu", "--seam", "--normals", "--rough"):
    ap.add_argument(k)
a, _ = ap.parse_known_args()
time.sleep(1.5)
out = Path(a.out)
for n in ("albedo", "normal", "height", "roughness", "ao", "preview_tile"):
    (out / f"{n}.png").write_bytes(b"png")
print(json.dumps({"seam": 1.0, "gpu": a.gpu}))
