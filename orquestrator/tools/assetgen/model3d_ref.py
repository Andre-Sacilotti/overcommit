"""Imagem de referencia de um objeto para imagem -> 3D: Qwen-Image (objeto unico, fundo branco, vista 3/4) e o fundo
recortado com BiRefNet (ONNX na CPU). Uso: python model3d_ref.py --prompt "..." --out DIR [--seed N] [--gpu 1]
Saida: DIR/ref.png e DIR/ref_rgba.png; imprime um JSON com os tempos e a caixa do objeto."""
from __future__ import annotations

import argparse
import json
import secrets
import time
from pathlib import Path

import numpy as np
from PIL import Image

from common import qwen_image

STYLE = ("single object, game asset, centered, the whole object fully visible with margin, three-quarter view "
         "from slightly above, plain pure white background, soft even studio lighting, no cast shadow, no text, "
         "sharp detailed textures")
BIREFNET = Path.home() / ".u2net/birefnet-general-lite.onnx"


def cutout(src: Path, dst: Path) -> tuple[int, int, int, int] | None:
    import onnxruntime as ort
    sess = ort.InferenceSession(str(BIREFNET), providers=["CPUExecutionProvider"])
    inp = sess.get_inputs()[0]
    side = inp.shape[2] if isinstance(inp.shape[2], int) else 1024
    im = Image.open(src).convert("RGB")
    x = np.asarray(im.resize((side, side), Image.BILINEAR), np.float32) / 255.0
    x = (x - [0.485, 0.456, 0.406]) / [0.229, 0.224, 0.225]
    y = sess.run(None, {inp.name: x.transpose(2, 0, 1)[None].astype(np.float32)})[0][0, 0]
    m = 1 / (1 + np.exp(-y)) if y.min() < 0 or y.max() > 1 else y
    m = Image.fromarray((np.clip(m, 0, 1) * 255).astype(np.uint8)).resize(im.size, Image.BILINEAR)
    out = im.convert("RGBA")
    out.putalpha(m)
    out.save(dst)
    return m.point(lambda v: 255 if v > 127 else 0).getbbox()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt", required=True)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--seed", type=int, default=-1)
    ap.add_argument("--gpu", default="1")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    seed = a.seed if a.seed >= 0 else secrets.randbelow(2 ** 31 - 1)
    prompt = f"{a.prompt.strip().rstrip('.')}. {STYLE}"
    rep = {"seed": seed, "full_prompt": prompt}
    rep["ref_s"] = round(qwen_image(prompt, a.out / "ref.png", seed=seed, size=1024, gpu=a.gpu), 1)
    t = time.time()
    box = cutout(a.out / "ref.png", a.out / "ref_rgba.png")
    rep["cutout_s"] = round(time.time() - t, 1)
    rep["bbox"] = box
    if box is None or (box[2] - box[0]) * (box[3] - box[1]) < 0.02 * 1024 * 1024:
        rep["warning"] = "objeto pequeno ou nao encontrado no recorte"
    print(json.dumps(rep, ensure_ascii=False))


if __name__ == "__main__":
    main()
