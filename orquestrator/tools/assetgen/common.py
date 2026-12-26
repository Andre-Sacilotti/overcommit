"""Partes comuns das ferramentas de assets: o Qwen-Image pelo sd-cli (com a GPU ja reservada pelo agendador), nomes."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

ORQ = Path(__file__).resolve().parents[2]
if str(ORQ) not in sys.path:
    sys.path.insert(0, str(ORQ))

from orq.image_gen.config import settings as IMG  # noqa: E402
from orq.image_gen.engine import TURBO_SIGMAS  # noqa: E402

ASSETGEN = Path.home() / "strata/assetgen"


def slug(text: str, limit: int = 40) -> str:
    t = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    t = re.sub(r"[^a-zA-Z0-9]+", "-", t.lower()).strip("-")
    return (t[:limit].rstrip("-") or "asset")


def qwen_image(prompt: str, out: Path, *, seed: int, size: int = 1024, gpu: str = "1", circular: bool = False,
               init: Path | None = None, mask: Path | None = None, strength: float | None = None,
               negative: str = "", timeout: float = 600) -> float:
    """Uma imagem do Qwen-Image-2.1-Turbo (8 passos). Devolve os segundos. Levanta RuntimeError se falhar."""
    cmd = [str(IMG.sd_cli), "--diffusion-model", str(IMG.diffusion_model), "--llm", str(IMG.text_encoder),
           "--vae", str(IMG.vae), "-p", prompt, "--steps", "8", "--cfg-scale", "1.0", "--sampling-method", "euler",
           "-W", str(size), "-H", str(size), "--diffusion-fa", "--seed", str(seed), "--sigmas", TURBO_SIGMAS,
           "-o", str(out)]
    if negative:
        cmd += ["-n", negative]
    if circular:
        cmd += ["--circular"]
    if init is not None:
        cmd += ["-i", str(init)]
    if mask is not None:
        cmd += ["--mask", str(mask)]
    if strength is not None:
        cmd += ["--strength", f"{strength:.3f}"]
    env = dict(os.environ, CUDA_VISIBLE_DEVICES=str(gpu), CUDA_DEVICE_ORDER="PCI_BUS_ID")
    if IMG.ld_library_path:
        env["LD_LIBRARY_PATH"] = IMG.ld_library_path
    t = time.time()
    r = subprocess.run(cmd, env=env, cwd=str(IMG.model_dir), capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0 or not out.exists():
        raise RuntimeError(f"sd-cli rc={r.returncode}: {(r.stdout + r.stderr)[-800:]}")
    return time.time() - t
