"""Imagem (RGBA, fundo recortado) -> GLB com Hunyuan3D-2.1: forma (DiT flow matching) e textura PBR multivista
(env ag-hy21, uma GPU de 12 GB: o VAE decodifica uma imagem por vez e o DINO so fica na GPU enquanto roda).
Uso: python gen_hy21.py --image ref_rgba.png --out raw.glb [--seed N] [--no-paint] [--views 6]
Imprime um JSON com tempos e picos de VRAM."""
import argparse
import gc
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path.home() / "strata/assetgen/src/Hunyuan3D-2.1"
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "hy3dshape"), str(ROOT / "hy3dpaint")]
os.environ.setdefault("HY3DGEN_MODELS", str(Path.home() / "strata/assetgen/models"))
ap = argparse.ArgumentParser()
ap.add_argument("--image", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--seed", type=int, default=7)
ap.add_argument("--views", type=int, default=6)
ap.add_argument("--no-paint", action="store_true")
a = ap.parse_args()
out = Path(a.out).resolve()
work = out.parent / "hy21"
work.mkdir(parents=True, exist_ok=True)
image = str(Path(a.image).resolve())
os.chdir(ROOT)   # (a config da textura usa caminhos relativos)

import torch  # noqa: E402
from PIL import Image  # noqa: E402

rep = {}
t = time.time()
from hy3dshape.pipelines import Hunyuan3DDiTFlowMatchingPipeline  # noqa: E402
pipe = Hunyuan3DDiTFlowMatchingPipeline.from_pretrained("tencent/Hunyuan3D-2.1", device="cuda:0")
mesh = pipe(image=Image.open(image), generator=torch.manual_seed(a.seed % (2 ** 31)))[0]
mesh.export(work / "shape.obj")
rep["shape_s"] = round(time.time() - t, 1)
rep["shape_faces"] = int(len(mesh.faces))
rep["shape_peak_gib"] = round(torch.cuda.max_memory_reserved() / 2 ** 30, 2)
del pipe, mesh
gc.collect()
torch.cuda.empty_cache()
torch.cuda.reset_peak_memory_stats()
if a.no_paint:
    subprocess.run(["blender", "-b", "--factory-startup", "-P", str(HERE / "obj2glb.py"), "--",
                    str(work / "shape.obj"), str(out)], capture_output=True, check=True)
    print(json.dumps(rep))
    sys.exit(0)

t = time.time()
from textureGenPipeline import Hunyuan3DPaintConfig, Hunyuan3DPaintPipeline  # noqa: E402
cfg = Hunyuan3DPaintConfig(max_num_view=a.views, resolution=512)
cfg.realesrgan_ckpt_path = str(ROOT / "hy3dpaint/ckpt/RealESRGAN_x4plus.pth")
cfg.multiview_cfg_path = str(ROOT / "hy3dpaint/cfgs/hunyuan-paint-pbr.yaml")
paint = Hunyuan3DPaintPipeline(cfg)
mv = paint.models["multiview_model"]
mv.pipeline.vae.enable_slicing()
if hasattr(mv, "dino_v2"):
    dino, dev = mv.dino_v2.to("cpu"), mv.device

    class Swap(torch.nn.Module):
        def __init__(self, m):
            super().__init__()
            self.m = m

        def forward(self, *x, **k):
            self.m.to(dev)
            try:
                return self.m(*x, **k)
            finally:
                self.m.to("cpu")
                torch.cuda.empty_cache()
    mv.dino_v2 = Swap(dino)
torch.cuda.empty_cache()
rep["paint_load_s"] = round(time.time() - t, 1)
t = time.time()
paint(mesh_path=str(work / "shape.obj"), image_path=image, output_mesh_path=str(work / "textured.obj"),
      save_glb=False)
rep["paint_s"] = round(time.time() - t, 1)
rep["paint_peak_gib"] = round(torch.cuda.max_memory_reserved() / 2 ** 30, 2)
subprocess.run(["blender", "-b", "--factory-startup", "-P", str(HERE / "obj2glb.py"), "--",
                str(work / "textured.obj"), str(out)], capture_output=True, check=True)
print(json.dumps(rep))
