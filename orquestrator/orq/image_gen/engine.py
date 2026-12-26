from __future__ import annotations

import asyncio
import os
import re
import secrets
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from .config import Settings

# Turbo's own 8-step schedule, from the model card / Unsloth docs.
TURBO_SIGMAS = "1.0,0.978453,0.95418,0.926626,0.89508,0.845148,0.704534,0.414568,0.0"

_ACTIVE_PROC: asyncio.subprocess.Process | None = None


async def kill_active() -> None:
    """Kill a running sd-cli (used on service shutdown)."""
    proc = _ACTIVE_PROC
    if proc is not None and proc.returncode is None:
        proc.kill()
        try:
            await proc.wait()
        except ProcessLookupError:
            pass


class GpuBusy(RuntimeError):
    """The chat scheduler is using (or about to use) the GPU."""

    def __init__(self, message: str, status: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status or {}


class GenerationError(RuntimeError):
    pass


@dataclass
class Gpu:
    index: int
    total_mib: int
    free_mib: int
    util: int


def list_gpus() -> list[Gpu]:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=index,memory.total,memory.free,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GenerationError(f"nvidia-smi indisponivel: {exc}") from exc
    gpus: list[Gpu] = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 4:
            continue
        gpus.append(
            Gpu(
                index=int(parts[0]),
                total_mib=int(parts[1]),
                free_mib=int(parts[2]),
                util=int(float(parts[3])),
            )
        )
    return gpus


def gpu_snapshot() -> list[dict[str, Any]]:
    return [g.__dict__ for g in list_gpus()]


def pick_gpu(cfg: Settings) -> Gpu:
    gpus = list_gpus()
    if not gpus:
        raise GenerationError("nenhuma GPU visivel")
    if cfg.gpu not in ("", "auto"):
        wanted = int(cfg.gpu)
        for gpu in gpus:
            if gpu.index == wanted:
                return gpu
        raise GenerationError(f"GPU {wanted} nao encontrada")
    return max(gpus, key=lambda g: g.free_mib)


async def scheduler_status(cfg: Settings) -> dict[str, Any] | None:
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            r = await client.get(f"{cfg.scheduler_url}/status")
            if r.status_code != 200:
                return None
            data = r.json()
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _brief_status(st: dict[str, Any] | None) -> dict[str, Any] | None:
    if not st:
        return None
    return {
        "state": st.get("state"),
        "current": st.get("current"),
        "inflight": st.get("inflight") or {},
        "waiting": st.get("waiting") or [],
    }


async def scheduler_stop(cfg: Settings) -> bool:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(
                f"{cfg.scheduler_url}/admin/stop",
                headers={
                    "Host": "127.0.0.1:8080",
                    "Origin": "http://127.0.0.1:8080",
                },
            )
            return r.status_code == 200
    except Exception:
        return False


async def wait_scheduler_stopped(cfg: Settings) -> dict[str, Any]:
    deadline = time.monotonic() + cfg.stop_timeout_s
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        last = await scheduler_status(cfg)
        if last is not None:
            if last.get("state") == "stopped" and not last.get("current"):
                return last
            if last.get("inflight") or last.get("waiting"):
                raise GpuBusy(
                    "chat chegou durante o handoff; nao vou disputar a GPU",
                    _brief_status(last),
                )
        await asyncio.sleep(1.0)
    raise GpuBusy(
        "agendador nao parou a tempo",
        _brief_status(last),
    )


async def wait_gpu_free(
    cfg: Settings, gpu_index: int, timeout: float | None = None
) -> Gpu:
    deadline = time.monotonic() + (
        cfg.free_timeout_s if timeout is None else timeout
    )
    last: Gpu | None = None
    while time.monotonic() < deadline:
        for gpu in list_gpus():
            if gpu.index == gpu_index:
                last = gpu
                if gpu.free_mib >= cfg.required_free_mib:
                    return gpu
        await asyncio.sleep(1.0)
    detail = (
        f"GPU {gpu_index}: {last.free_mib} MiB livres, "
        f"preciso de {cfg.required_free_mib} MiB"
        if last
        else f"GPU {gpu_index} sumiu"
    )
    raise GpuBusy(f"VRAM insuficiente ({detail})")


async def ensure_gpu(cfg: Settings, wait_for_gpu: bool = True) -> tuple[Gpu, dict[str, Any]]:
    """Stop the LLM scheduler (only when idle) and return a free GPU.

    The scheduler is never killed mid-request. If a request is in flight the
    call is refused (or waits `ORQ_IMAGE_WAIT_INFLIGHT_S` seconds first).
    """
    st = await scheduler_status(cfg)
    deadline = time.monotonic() + max(0.0, cfg.wait_inflight_s)

    while st and (st.get("inflight") or st.get("waiting")):
        if time.monotonic() >= deadline:
            raise GpuBusy(
                "agendador com chat em andamento; tente de novo quando estiver ocioso",
                _brief_status(st),
            )
        await asyncio.sleep(2.0)
        st = await scheduler_status(cfg)

    if st is not None:
        state = st.get("state")
        if state == "starting":
            raise GpuBusy("um modelo LLM esta carregando", _brief_status(st))
        if state in ("ready", "stopping") or st.get("current"):
            if not cfg.allow_stop:
                raise GpuBusy(
                    "LLM carregado e ORQ_IMAGE_ALLOW_STOP=0", _brief_status(st)
                )
            if not await scheduler_stop(cfg):
                raise GpuBusy("POST /admin/stop falhou", _brief_status(st))
            st = await wait_scheduler_stopped(cfg)

    gpu = pick_gpu(cfg)
    if not wait_for_gpu:
        if gpu.free_mib < cfg.required_free_mib:
            raise GpuBusy(
                f"GPU {gpu.index} com {gpu.free_mib} MiB livres; "
                f"preciso de {cfg.required_free_mib} MiB"
            )
    else:
        gpu = await wait_gpu_free(cfg, gpu.index)

    # Final check: a chat may have arrived while the scheduler was stopping or
    # while we waited for VRAM. Do not start sd-cli if that happened.
    st2 = await scheduler_status(cfg)
    if st2 is not None:
        state = st2.get("state")
        if state not in ("stopped",) or st2.get("inflight") or st2.get("waiting"):
            raise GpuBusy(
                "chat chegou durante o handoff; nao vou disputar a GPU",
                _brief_status(st2),
            )
    return gpu, (st2 or st or {})


def _slug(prompt: str, limit: int = 42) -> str:
    text = re.sub(r"[^a-zA-Z0-9]+", "-", prompt.strip().lower()).strip("-")
    return (text[:limit].rstrip("-") or "image")


def _log_tail(path: Path, lines: int = 30) -> str:
    try:
        data = path.read_text(errors="replace").splitlines()
        return "\n".join(data[-lines:])
    except OSError:
        return ""


def _convert(seed_png: Path, final: Path, fmt: str) -> None:
    if fmt == "png":
        shutil.move(str(seed_png), str(final))
        return
    with Image.open(seed_png) as im:
        im.convert("RGB").save(final, format="JPEG", quality=92)
    seed_png.unlink(missing_ok=True)


async def generate(
    cfg: Settings,
    *,
    prompt: str,
    negative_prompt: str = "",
    width: int = 1024,
    height: int = 1024,
    steps: int = 8,
    seed: int | None = None,
    output_format: str = "png",
    wait_for_gpu: bool = True,
) -> dict[str, Any]:
    prompt = (prompt or "").strip()
    if not prompt:
        raise ValueError("prompt vazio")
    if width % 32 or height % 32:
        raise ValueError("width/height devem ser multiplos de 32")
    if not (256 <= width <= 2048 and 256 <= height <= 2048):
        raise ValueError("width/height devem ficar entre 256 e 2048")
    if width * height > cfg.max_pixels:
        raise ValueError(
            f"resolucao {width}x{height} acima do limite de {cfg.max_pixels} pixels"
        )
    if not (1 <= steps <= 50):
        raise ValueError("steps deve ficar entre 1 e 50")

    fmt = "jpeg" if output_format.lower() in ("jpg", "jpeg") else "png"
    missing = cfg.missing_files()
    if missing:
        raise GenerationError(
            "arquivos ausentes: " + ", ".join(str(p) for p in missing)
        )

    cfg.images_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = cfg.state_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    if seed is None or int(seed) < 0:
        seed = secrets.randbelow(2**31 - 1)
    seed = int(seed)

    gpu, st = await ensure_gpu(cfg, wait_for_gpu=wait_for_gpu)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = f"{stamp}-{_slug(prompt)}-s{seed}"
    tmp_png = cfg.images_dir / f".{base}.tmp.png"
    final = cfg.images_dir / f"{base}.{'jpg' if fmt == 'jpeg' else 'png'}"
    log_path = logs_dir / f"gen-{base}.log"

    cmd = [
        str(cfg.sd_cli),
        "--diffusion-model",
        str(cfg.diffusion_model),
        "--llm",
        str(cfg.text_encoder),
        "--vae",
        str(cfg.vae),
        "-p",
        prompt,
        "--steps",
        str(steps),
        "--cfg-scale",
        "1.0",
        "--sampling-method",
        "euler",
        "-W",
        str(width),
        "-H",
        str(height),
        "--diffusion-fa",
        "--seed",
        str(seed),
        "-o",
        str(tmp_png),
    ]
    if steps == 8:
        cmd += ["--sigmas", TURBO_SIGMAS]
    else:
        # Turbo was trained for its own 8-step schedule; other counts are
        # accepted for experiments but use sd.cpp's default schedule.
        pass
    if negative_prompt.strip():
        cmd += ["-n", negative_prompt.strip()]
    if cfg.vae_tiling:
        cmd += ["--vae-tiling"]
    if cfg.extra_args.strip():
        cmd += shlex.split(cfg.extra_args)

    env = os.environ.copy()
    env["CUDA_VISIBLE_DEVICES"] = str(gpu.index)
    env.setdefault("CUDA_DEVICE_ORDER", "PCI_BUS_ID")
    if cfg.ld_library_path:
        env["LD_LIBRARY_PATH"] = cfg.ld_library_path + (
            os.pathsep + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else ""
        )

    started = time.monotonic()
    global _ACTIVE_PROC
    with log_path.open("wb") as logf:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=logf,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
            cwd=str(cfg.model_dir),
        )
        _ACTIVE_PROC = proc
        try:
            rc = await asyncio.wait_for(
                proc.wait(), timeout=cfg.generation_timeout_s
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise GenerationError(
                f"sd-cli excedeu {cfg.generation_timeout_s:.0f}s; log: {log_path}"
            )
        except asyncio.CancelledError:
            # Client disconnected or service is stopping: never leave sd-cli
            # holding the GPU.
            proc.kill()
            await proc.wait()
            raise
        finally:
            if _ACTIVE_PROC is proc:
                _ACTIVE_PROC = None
    if rc != 0:
        raise GenerationError(
            f"sd-cli saiu com codigo {rc}; log: {log_path}\n"
            f"{_log_tail(log_path)}"
        )
    if not tmp_png.exists():
        raise GenerationError(
            f"sd-cli nao gerou {tmp_png}; log: {log_path}\n{_log_tail(log_path)}"
        )

    _convert(tmp_png, final, fmt)
    with Image.open(final) as im:
        out_w, out_h = im.size
        actual_format = (im.format or fmt).upper()

    elapsed = time.monotonic() - started
    # sd-cli is a one-shot process: when it exits, VRAM is released. Give the
    # driver a moment before reporting success.
    try:
        await wait_gpu_free(cfg, gpu.index, timeout=10.0)
    except GpuBusy:
        pass

    return {
        "path": str(final),
        "url": f"http://{cfg.host}:{cfg.port}/images/{final.name}",
        "width": out_w,
        "height": out_h,
        "seed": seed,
        "elapsed_s": round(elapsed, 2),
        "steps": steps,
        "format": actual_format,
        "model": "Qwen-Image-2.1-Turbo Q4_K_M",
        "engine": "stable-diffusion.cpp (sd-cli)",
        "gpu": gpu.index,
        "log": str(log_path),
        "scheduler": _brief_status(st),
    }
