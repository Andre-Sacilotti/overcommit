"""Imagem (RGBA, fundo recortado) -> GLB texturizado com TRELLIS image-large (env ag-trellis).
Uso: python gen_trellis.py --image ref_rgba.png --out raw.glb [--seed N]   (imprime um JSON com tempos e VRAM)"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("ATTN_BACKEND", "xformers")
os.environ.setdefault("SPCONV_ALGO", "native")
sys.path.insert(0, str(Path.home() / "strata/assetgen/src/TRELLIS"))

import torch  # noqa: E402
from PIL import Image  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--image", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--seed", type=int, default=7)
ap.add_argument("--texture", type=int, default=2048)
a = ap.parse_args()
from trellis.pipelines import TrellisImageTo3DPipeline  # noqa: E402
from trellis.utils import postprocessing_utils  # noqa: E402

t0 = time.time()
pipe = TrellisImageTo3DPipeline.from_pretrained("microsoft/TRELLIS-image-large")
pipe.cuda()
load_s = time.time() - t0
t = time.time()
out = pipe.run(Image.open(a.image), seed=a.seed % (2 ** 31), formats=["gaussian", "mesh"])
gen_s = time.time() - t
t = time.time()
glb = postprocessing_utils.to_glb(out["gaussian"][0], out["mesh"][0], simplify=0.9, texture_size=a.texture)
glb.export(a.out)
print(json.dumps({"load_s": round(load_s, 1), "gen_s": round(gen_s, 1), "bake_s": round(time.time() - t, 1),
                  "peak_gib": round(torch.cuda.max_memory_reserved() / 2 ** 30, 2)}))
