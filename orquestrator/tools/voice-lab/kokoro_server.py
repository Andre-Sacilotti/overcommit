#!/usr/bin/env python3
"""Kokoro-82M local TTS server for the voice service (port 9001).

OpenAI-ish surface:
  GET  /health
  GET  /v1/models
  POST /v1/audio/speech   {"input": "...", "voice": "pf_dora", "speed": 1.0}

Runs entirely from the local Kokoro snapshot in ~/strata/models/kokoro; no
network access. One synthesis at a time (a lock), like the other local
servers. Output: PCM16 WAV at 24 kHz (or raw little-endian PCM with
response_format=pcm).

Environment: KOKORO_MODEL_DIR, KOKORO_DEVICE (cpu|cuda), KOKORO_HOST,
KOKORO_PORT, KOKORO_MAX_CHARS (4000).
"""
from __future__ import annotations

import io
import logging
import os
import threading
import time
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

from kokoro import KPipeline
from kokoro.model import KModel

ROOT = Path(os.environ.get("KOKORO_MODEL_DIR", "/home/user/strata/models/kokoro"))
DEVICE = os.environ.get("KOKORO_DEVICE", "cpu")
HOST = os.environ.get("KOKORO_HOST", "127.0.0.1")
PORT = int(os.environ.get("KOKORO_PORT", "9001"))
MAX_CHARS = int(os.environ.get("KOKORO_MAX_CHARS", "4000"))
SAMPLE_RATE = 24000

# Voices documented for Brazilian Portuguese in VOICES.md.
VOICES = {
    "pf_dora": ROOT / "voices" / "pf_dora.pt",
    "pm_alex": ROOT / "voices" / "pm_alex.pt",
    "pm_santa": ROOT / "voices" / "pm_santa.pt",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("kokoro-server")

app = FastAPI(title="Kokoro-82M voice service")
_lock = threading.Lock()
_state: dict = {}


class SpeechRequest(BaseModel):
    input: str = Field(min_length=1, max_length=MAX_CHARS)
    voice: str = "pf_dora"
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    response_format: str = "wav"


@app.on_event("startup")
def load() -> None:
    t0 = time.time()
    requested = "cuda:0" if DEVICE.startswith("cuda") else "cpu"
    km = KModel(
        repo_id="hexgrad/Kokoro-82M",
        config=str(ROOT / "config.json"),
        model=str(ROOT / "kokoro-v1_0.pth"),
    ).to(requested).eval()
    # Portuguese is the target; the three voices all start with "p".
    pipe = KPipeline(lang_code="p", repo_id="hexgrad/Kokoro-82M", model=km, device=requested)
    for name, path in VOICES.items():
        if not path.exists():
            raise RuntimeError(f"missing voice {name}: {path}")
        pipe.voices[name] = torch.load(path, map_location="cpu", weights_only=True)
    _state.update(model=km, pipe=pipe, device=requested, load_s=time.time() - t0)
    log.info("loaded Kokoro-82M on %s in %.2fs", requested, _state["load_s"])


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok" if _state else "loading",
        "model": "hexgrad/Kokoro-82M",
        "device": _state.get("device"),
        "sample_rate": SAMPLE_RATE,
        "load_seconds": round(_state.get("load_s", 0.0), 2),
        "voices": list(VOICES),
        "max_chars": MAX_CHARS,
        "cuda": torch.cuda.is_available(),
        "cuda_visible": os.environ.get("CUDA_VISIBLE_DEVICES"),
        "vram_mb": round(torch.cuda.memory_allocated() / 1048576, 1) if torch.cuda.is_available() else 0,
    }


@app.get("/v1/models")
def models() -> dict:
    return {
        "object": "list",
        "data": [{"id": "kokoro-82m", "object": "model", "owned_by": "hexgrad",
                  "voices": list(VOICES), "sample_rate": SAMPLE_RATE}],
    }


@app.post("/v1/audio/speech")
def speech(req: SpeechRequest) -> Response:
    if not _state:
        raise HTTPException(503, "model still loading")
    if req.voice not in VOICES:
        raise HTTPException(400, f"voice must be one of {list(VOICES)}")
    if req.response_format not in ("wav", "pcm"):
        raise HTTPException(400, "response_format must be wav or pcm")
    t0 = time.time()
    try:
        with _lock, torch.inference_mode():
            chunks = [out.audio for out in _state["pipe"](req.input, voice=req.voice, speed=req.speed)]
        if not chunks:
            raise HTTPException(400, "no audio produced")
        audio = np.concatenate([c.detach().cpu().numpy() for c in chunks]).astype(np.float32)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("synthesis failed")
        raise HTTPException(500, f"synthesis failed: {exc}") from exc
    synth_s = time.time() - t0
    audio_s = len(audio) / SAMPLE_RATE
    log.info(
        "speech voice=%s chars=%d audio=%.2fs synth=%.2fs rtf=%.2f",
        req.voice, len(req.input), audio_s, synth_s, synth_s / max(audio_s, 1e-9),
    )
    if req.response_format == "pcm":
        pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()
        return Response(
            pcm,
            media_type="audio/pcm",
            headers={"X-Sample-Rate": str(SAMPLE_RATE), "X-Synth-Seconds": f"{synth_s:.3f}"},
        )
    buf = io.BytesIO()
    sf.write(buf, audio, SAMPLE_RATE, format="WAV", subtype="PCM_16")
    return Response(
        buf.getvalue(),
        media_type="audio/wav",
        headers={"X-Sample-Rate": str(SAMPLE_RATE), "X-Synth-Seconds": f"{synth_s:.3f}"},
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
