from __future__ import annotations

import asyncio
import base64
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, engine
from .config import Settings, settings

cfg: Settings = settings
cfg.images_dir.mkdir(parents=True, exist_ok=True)
(cfg.state_dir / "logs").mkdir(parents=True, exist_ok=True)


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    # Never leave an sd-cli process holding VRAM after the service exits.
    await engine.kill_active()


app = FastAPI(
    title="Orquestrator Image Generation",
    version=__version__,
    docs_url="/docs",
    redoc_url=None,
    lifespan=lifespan,
)


class ServiceState:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.generating = False
        self.waiting = 0
        self.started_at = time.time()
        self.generations = 0
        self.last: dict[str, Any] | None = None
        self.last_error: str | None = None


SERVICE = ServiceState()


def _local_ok(request: Request) -> bool:
    host = request.headers.get("host", "").split(":")[0].strip("[]")
    if host and host not in ("127.0.0.1", "localhost", "::1"):
        return False
    origin = request.headers.get("origin")
    if origin:
        origin_host = origin.split("//", 1)[-1].split("/", 1)[0].split(":")[0].strip("[]")
        if origin_host not in ("127.0.0.1", "localhost", "::1"):
            return False
    if cfg.token:
        supplied = request.headers.get("x-api-key", "")
        auth = request.headers.get("authorization", "")
        if supplied != cfg.token and auth != f"Bearer {cfg.token}":
            return False
    return True


def _err(status: int, code: str, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message, **extra}},
    )


@app.exception_handler(engine.GpuBusy)
async def _gpu_busy(_: Request, exc: engine.GpuBusy) -> JSONResponse:
    return _err(409, "gpu_busy", str(exc), scheduler=exc.status)


@app.exception_handler(engine.GenerationError)
async def _generation_error(_: Request, exc: engine.GenerationError) -> JSONResponse:
    SERVICE.last_error = str(exc)
    return _err(500, "generation_failed", str(exc))


@app.exception_handler(ValueError)
async def _value_error(_: Request, exc: ValueError) -> JSONResponse:
    return _err(400, "bad_request", str(exc))


class GenerateRequest(BaseModel):
    prompt: str = Field(..., min_length=1)
    negative_prompt: str = ""
    width: int = 1024
    height: int = 1024
    steps: int = 8
    seed: int | None = None
    output_format: Literal["png", "jpeg", "jpg"] = "png"
    wait_for_gpu: bool = True


async def _run(req: GenerateRequest) -> dict[str, Any]:
    SERVICE.waiting += 1
    try:
        await asyncio.wait_for(SERVICE.lock.acquire(), timeout=cfg.queue_timeout_s)
    except asyncio.TimeoutError:
        raise engine.GenerationError(
            f"fila de imagens cheia por mais de {cfg.queue_timeout_s:.0f}s"
        )
    finally:
        SERVICE.waiting -= 1
    SERVICE.generating = True
    try:
        result = await engine.generate(
            cfg,
            prompt=req.prompt,
            negative_prompt=req.negative_prompt,
            width=req.width,
            height=req.height,
            steps=req.steps,
            seed=req.seed,
            output_format=req.output_format,
            wait_for_gpu=req.wait_for_gpu,
        )
        SERVICE.generations += 1
        SERVICE.last = result
        SERVICE.last_error = None
        return result
    finally:
        SERVICE.generating = False
        SERVICE.lock.release()


@app.get("/")
async def root() -> dict[str, Any]:
    return {
        "service": "orquestrator-image-gen",
        "version": __version__,
        "model": "Qwen-Image-2.1-Turbo Q4_K_M",
        "engine": "stable-diffusion.cpp",
        "endpoints": ["/generate", "/v1/images/generations", "/images/<file>", "/healthz", "/status"],
    }


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    missing = [str(p) for p in cfg.missing_files()]
    return {
        "ok": True,
        "ready": not missing,
        "missing": missing,
        "service": "orquestrator-image-gen",
        "version": __version__,
        "state": "generating" if SERVICE.generating else "idle",
        "queue": SERVICE.waiting,
        "model": "Qwen-Image-2.1-Turbo Q4_K_M",
        "engine": "stable-diffusion.cpp (sd-cli)",
        "uptime_s": round(time.time() - SERVICE.started_at, 1),
    }


@app.get("/status")
async def status() -> dict[str, Any]:
    st = await engine.scheduler_status(cfg)
    gpus: list[dict[str, Any]] = []
    try:
        gpus = engine.gpu_snapshot()
    except engine.GenerationError:
        pass
    files = sorted(cfg.images_dir.glob("*.png")) + sorted(cfg.images_dir.glob("*.jpg"))
    return {
        "service": "orquestrator-image-gen",
        "version": __version__,
        "state": "generating" if SERVICE.generating else "idle",
        "queue": SERVICE.waiting,
        "generations": SERVICE.generations,
        "last": SERVICE.last,
        "last_error": SERVICE.last_error,
        "ready": not cfg.missing_files(),
        "policy": {
            "sequential": True,
            "allow_stop": cfg.allow_stop,
            "required_free_mib": cfg.required_free_mib,
            "wait_inflight_s": cfg.wait_inflight_s,
            "gpu": cfg.gpu,
        },
        "scheduler": engine._brief_status(st),
        "gpus": gpus,
        "images_dir": str(cfg.images_dir),
        "images": len(files),
    }


@app.get("/v1/models")
async def list_models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [
            {
                "id": "qwen-image-2.1-turbo",
                "object": "model",
                "created": 0,
                "owned_by": "orquestrator",
            }
        ],
    }


@app.post("/generate")
async def generate(request: Request) -> dict[str, Any]:
    if not _local_ok(request):
        return _err(403, "forbidden", "origem nao permitida")
    try:
        body = await request.json()
    except Exception:
        raise ValueError("JSON invalido")
    req = GenerateRequest(**body)
    return await _run(req)


def _parse_size(raw: str | None) -> tuple[int, int]:
    if not raw or raw == "auto":
        return cfg.default_width, cfg.default_height
    try:
        w, h = raw.lower().split("x", 1)
        return int(w), int(h)
    except (ValueError, AttributeError):
        return cfg.default_width, cfg.default_height


@app.post("/v1/images/generations")
async def openai_images(request: Request) -> dict[str, Any]:
    if not _local_ok(request):
        return _err(403, "forbidden", "origem nao permitida")
    try:
        body = await request.json()
    except Exception:
        raise ValueError("JSON invalido")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt vazio")
    width, height = _parse_size(body.get("size"))
    steps = int(body.get("steps") or cfg.default_steps)
    base_seed = body.get("seed")
    n = max(1, min(int(body.get("n") or 1), 4))
    response_format = body.get("response_format") or "b64_json"

    out: list[dict[str, Any]] = []
    for i in range(n):
        seed = None if base_seed in (None, "") else int(base_seed) + i
        req = GenerateRequest(
            prompt=prompt,
            negative_prompt=str(body.get("negative_prompt") or ""),
            width=width,
            height=height,
            steps=steps,
            seed=seed,
            output_format="png",
        )
        result = await _run(req)
        if response_format == "b64_json":
            data = base64.b64encode(Path(result["path"]).read_bytes()).decode("ascii")
            out.append({"b64_json": data, "revised_prompt": prompt})
        else:
            out.append({"url": result["url"], "revised_prompt": prompt})
    return {"created": int(time.time()), "data": out}


app.mount("/images", StaticFiles(directory=str(cfg.images_dir)), name="images")


def main() -> None:
    import uvicorn

    uvicorn.run(
        "orq.image_gen.service:app",
        host=cfg.host,
        port=cfg.port,
        log_level="info",
        access_log=True,
    )


if __name__ == "__main__":
    main()
