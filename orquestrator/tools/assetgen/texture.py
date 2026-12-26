"""Textura tileable para game dev: Qwen-Image -> albedo sem emenda -> normal, altura, rugosidade e AO.

Uso: python texture.py --prompt "rusty riveted steel plates" --out DIR [--seed N] [--size 1024] [--gpu 1]
       [--seam circular|inpaint|circular+inpaint] [--normals deepbump|classic] [--rough 0.7]
       [--from-albedo PNG]   (pula a geracao: so a emenda/mapas de uma imagem pronta)
Saida em DIR: albedo.png normal.png height.png roughness.png ao.png preview_tile.png report.json
O normal sai no padrao OpenGL (Y para cima), o do Godot e do Blender. Tudo calculado com borda circular: os
mapas repetem sem emenda como o albedo."""
from __future__ import annotations

import argparse
import json
import secrets
import time
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage as nd

from common import ASSETGEN, qwen_image

TEX_STYLE = ("seamless tileable texture, flat orthographic top-down view of the surface filling the whole frame, "
             "uniform even diffuse lighting, no shadows, no perspective, no vignette, no objects, no text, "
             "high detail, PBR albedo")
DEEPBUMP = ASSETGEN / "models/deepbump/deepbump256.onnx"


def load(p: Path) -> np.ndarray:
    return np.asarray(Image.open(p).convert("RGB"), dtype=np.float32) / 255.0


def save(a: np.ndarray, p: Path, mode: str | None = None):
    a = np.clip(a, 0, 1)
    if a.ndim == 2:
        Image.fromarray((a * 65535 + 0.5).astype(np.uint16) if mode == "16" else (a * 255 + 0.5).astype(np.uint8)
                        ).save(p)
    else:
        Image.fromarray((a * 255 + 0.5).astype(np.uint8)).save(p)


def lum(a: np.ndarray) -> np.ndarray:
    return a[..., 0] * 0.299 + a[..., 1] * 0.587 + a[..., 2] * 0.114


def norm01(x: np.ndarray, lo: float = 1, hi: float = 99) -> np.ndarray:
    a, b = np.percentile(x, [lo, hi])
    return np.clip((x - a) / (b - a + 1e-8), 0, 1)


def seam_ratio(a: np.ndarray) -> float:
    """Quanto a borda que da a volta difere de duas colunas (linhas) vizinhas do meio: ~1 = sem emenda."""
    g = lum(a) if a.ndim == 3 else a
    ix, iy = np.abs(np.diff(g, axis=1)).mean(), np.abs(np.diff(g, axis=0)).mean()
    wx, wy = np.abs(g[:, 0] - g[:, -1]).mean(), np.abs(g[0] - g[-1]).mean()
    return round(float(max(wx / (ix + 1e-8), wy / (iy + 1e-8))), 2)


# ---------------------------------------------------------------- emenda
def inpaint_seams(src: Path, prompt: str, seed: int, work: Path, gpu: str, circular: bool,
                  band_frac: float = 0.09, strength: float = 0.85) -> tuple[np.ndarray, float]:
    """Desloca a imagem pela metade (a emenda vira uma cruz no meio), repinta a cruz e cola so ela de volta.
    As bordas do resultado sao o meio da imagem original: continuas ao dar a volta."""
    a = load(src)
    h, w = a.shape[:2]
    r = np.roll(a, (h // 2, w // 2), axis=(0, 1))
    y, x = np.mgrid[0:h, 0:w]
    d = np.minimum(np.abs(x - w / 2 + 0.5), np.abs(y - h / 2 + 0.5))
    band = band_frac * w
    soft = np.clip((band - d) / (band * 0.4), 0, 1)          # (1 no miolo da faixa, rampa ate 0)
    hard = (d < band * 1.08).astype(np.float32)               # (o que o modelo pode repintar)
    save(r, work / "rolled.png")
    save(hard, work / "mask.png")
    dt = qwen_image(prompt, work / "inpaint.png", seed=seed + 1, size=w, gpu=gpu, circular=circular,
                    init=work / "rolled.png", mask=work / "mask.png", strength=strength)
    p = load(work / "inpaint.png")
    return p * soft[..., None] + r * (1 - soft[..., None]), dt


# ---------------------------------------------------------------- mapas
def height_classic(alb: np.ndarray) -> np.ndarray:
    g = lum(alb)
    w = g.shape[1]
    return norm01(nd.gaussian_filter(g, 1.0, mode="wrap") - nd.gaussian_filter(g, w / 24, mode="wrap"))


def normals_from_height(hgt: np.ndarray, bump: float = 0.35) -> np.ndarray:
    """OpenGL: n = (-dh/dx, +dh/dy da imagem, 1) normalizado; bump: inclinacao do percentil 90."""
    dx = nd.sobel(hgt, axis=1, mode="wrap") / 8
    dy = nd.sobel(hgt, axis=0, mode="wrap") / 8
    k = bump / (np.percentile(np.hypot(dx, dy), 90) + 1e-8)
    n = np.dstack([-dx * k, dy * k, np.ones_like(hgt)])
    return n / np.linalg.norm(n, axis=2, keepdims=True)


def normals_deepbump(alb: np.ndarray, tile: int = 256) -> np.ndarray:
    """DeepBump (cor -> normal, ONNX na CPU): blocos de 256 com metade de sobreposicao, pesos de Hann, borda circular."""
    import onnxruntime as ort
    sess = ort.InferenceSession(str(DEEPBUMP), providers=["CPUExecutionProvider"])
    g = alb.mean(axis=2).astype(np.float32)
    h, w = g.shape
    st = tile // 2
    gp = np.pad(g, ((tile, tile), (tile, tile)), mode="wrap")
    acc = np.zeros((3, *gp.shape), np.float32)
    wsum = np.zeros(gp.shape, np.float32)
    win = np.outer(np.hanning(tile), np.hanning(tile)).astype(np.float32) + 1e-3
    for y0 in range(0, gp.shape[0] - tile + 1, st):
        for x0 in range(0, gp.shape[1] - tile + 1, st):
            t = gp[None, None, y0:y0 + tile, x0:x0 + tile]
            pred = sess.run(None, {"input": t})[0][0]
            acc[:, y0:y0 + tile, x0:x0 + tile] += pred * win
            wsum[y0:y0 + tile, x0:x0 + tile] += win
    n = (acc / wsum)[:, tile:tile + h, tile:tile + w].transpose(1, 2, 0) - 0.5
    return n / (np.linalg.norm(n, axis=2, keepdims=True) + 1e-8)


def height_from_normals(n: np.ndarray) -> np.ndarray:
    """Frankot-Chellappa: a altura cujo gradiente melhor explica o normal (FFT: periodica, como a textura)."""
    nz = np.clip(n[..., 2], 0.15, None)
    gx, gy = -n[..., 0] / nz, n[..., 1] / nz          # dh/dx, dh/dy da imagem (OpenGL)
    h, w = gx.shape
    wx = 2 * np.pi * np.fft.fftfreq(w)[None, :]
    wy = 2 * np.pi * np.fft.fftfreq(h)[:, None]
    den = wx ** 2 + wy ** 2
    den[0, 0] = 1
    H = (-1j * wx * np.fft.fft2(gx) - 1j * wy * np.fft.fft2(gy)) / den
    H[0, 0] = 0
    return norm01(np.real(np.fft.ifft2(H)))


def roughness(alb: np.ndarray, hgt: np.ndarray, base: float) -> np.ndarray:
    """Palpite: base +- 0.2 - mais aspero onde o detalhe local e forte e nos vales escuros, mais liso nos altos."""
    g = lum(alb)
    m = nd.gaussian_filter(g, 3, mode="wrap")
    sd = np.sqrt(np.clip(nd.gaussian_filter(g * g, 3, mode="wrap") - m * m, 0, None))
    v = 0.5 * norm01(sd) + 0.3 * (1 - norm01(g)) + 0.2 * (1 - hgt)
    return np.clip(base + 0.4 * (v - v.mean()), 0.05, 1.0)


def ambient_occlusion(hgt: np.ndarray) -> np.ndarray:
    w = hgt.shape[1]
    cav = sum(np.maximum(0, nd.gaussian_filter(hgt, s, mode="wrap") - hgt) * k
              for s, k in ((w / 256, 1.0), (w / 64, 0.6), (w / 16, 0.3)))
    return np.clip(1 - 0.65 * norm01(cav, 0, 99.5), 0, 1)


def maps(alb: np.ndarray, method: str, rough: float) -> tuple[dict[str, np.ndarray], dict]:
    t = time.time()
    if method == "deepbump" and DEEPBUMP.exists():
        n = normals_deepbump(alb)
        hgt = height_from_normals(n)
    else:
        method = "classic"
        hgt = height_classic(alb)
        n = normals_from_height(hgt)
    out = {"normal": n * 0.5 + 0.5, "height": hgt, "roughness": roughness(alb, hgt, rough),
           "ao": ambient_occlusion(hgt)}
    return out, {"normals": method, "maps_s": round(time.time() - t, 1)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt", required=True)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--seed", type=int, default=-1)
    ap.add_argument("--size", type=int, default=1024)
    ap.add_argument("--gpu", default="1")
    ap.add_argument("--seam", default="circular", choices=["circular", "inpaint", "circular+inpaint"])
    ap.add_argument("--normals", default="deepbump", choices=["deepbump", "classic"])
    ap.add_argument("--rough", type=float, default=0.7)
    ap.add_argument("--from-albedo", type=Path)
    a = ap.parse_args()
    out: Path = a.out
    work = out / ".work"
    work.mkdir(parents=True, exist_ok=True)
    seed = a.seed if a.seed >= 0 else secrets.randbelow(2 ** 31 - 1)
    prompt = f"{a.prompt.strip().rstrip('.')}. {TEX_STYLE}"
    rep = {"prompt": a.prompt, "full_prompt": prompt, "seed": seed, "size": a.size, "seam": a.seam}
    raw = work / "raw.png"
    if a.from_albedo:
        Image.open(a.from_albedo).convert("RGB").save(raw)
    else:
        rep["gen_s"] = round(qwen_image(prompt, raw, seed=seed, size=a.size, gpu=a.gpu,
                                        circular="circular" in a.seam), 1)
    alb = load(raw)
    rep["seam_raw"] = seam_ratio(alb)
    if "inpaint" in a.seam:
        alb, dt = inpaint_seams(raw, prompt, seed, work, a.gpu, circular="circular" in a.seam)
        rep["inpaint_s"] = round(dt, 1)
    rep["seam"] = seam_ratio(alb)
    m, info = maps(alb, a.normals, a.rough)
    rep.update(info)
    save(alb, out / "albedo.png")
    save(m["normal"], out / "normal.png")
    save(m["height"], out / "height.png", "16")
    save(m["roughness"], out / "roughness.png")
    save(m["ao"], out / "ao.png")
    tile = np.tile(alb, (2, 2, 1))
    Image.fromarray((np.clip(tile, 0, 1) * 255).astype(np.uint8)).resize((1024, 1024), Image.LANCZOS).save(
        out / "preview_tile.png")
    rep["files"] = sorted(p.name for p in out.glob("*.png"))
    (out / "report.json").write_text(json.dumps(rep, indent=1, ensure_ascii=False))
    print(json.dumps(rep, ensure_ascii=False))


if __name__ == "__main__":
    main()
