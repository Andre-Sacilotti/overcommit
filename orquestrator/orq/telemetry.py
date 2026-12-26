"""Telemetria do agendador: tracos de requisicao, parser SSE e amostrador.

Nada aqui pode derrubar o caminho de atendimento: quem chama usa `contextlib.suppress`
em volta das gravacoes. O conteudo dos prompts nunca e lido nem gravado.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil
import httpx


@dataclass
class RequestTrace:
    """Medicoes de um pedido, do enfileiramento ao ultimo byte."""

    model: str
    aux: bool = False
    stream: bool = False
    t_enqueue: float = field(default_factory=time.monotonic)
    t_grant: float | None = None
    t_first_token: float | None = None
    t_end: float | None = None
    status: str = "ok"                 # ok | error | client_gone | cancelled
    http_status: int | None = None
    error: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    timings: dict[str, Any] = field(default_factory=dict)
    completion_chars: int = 0

    def grant(self):
        if self.t_grant is None:
            self.t_grant = time.monotonic()

    def first_token(self):
        if self.t_first_token is None:
            self.t_first_token = time.monotonic()

    def finish(self, status: str | None = None, http_status: int | None = None,
               error: str | None = None):
        if self.t_end is None:
            self.t_end = time.monotonic()
        if status is not None:
            self.status = status
        if http_status is not None:
            self.http_status = http_status
        if error is not None:
            self.error = error
        return self


class SSEUsageParser:
    """Consome um stream SSE sem alterar os bytes e guarda o ultimo usage/timings."""

    def __init__(self):
        self.buf = b""
        self.usage: dict[str, Any] = {}
        self.timings: dict[str, Any] = {}
        self.first_token_seen = False
        self.completion_chars = 0
        self.done = False

    def feed(self, chunk: bytes):
        if not chunk:
            return
        self.buf += chunk.replace(b"\r\n", b"\n")
        while b"\n\n" in self.buf:
            raw, self.buf = self.buf.split(b"\n\n", 1)
            self._event(raw)

    def _event(self, raw: bytes):
        data = b"\n".join(line[5:].strip() for line in raw.split(b"\n")
                          if line.startswith(b"data:"))
        if not data:
            return
        text = data.decode("utf-8", "replace").strip()
        if text == "[DONE]":
            self.done = True
            return
        try:
            obj = json.loads(text)
        except (ValueError, TypeError):
            return
        if isinstance(obj, dict):
            if isinstance(obj.get("usage"), dict):
                self.usage = obj["usage"]
            if isinstance(obj.get("timings"), dict):
                self.timings = obj["timings"]
            for choice in obj.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if not isinstance(delta, dict):
                    continue
                content = delta.get("content")
                if isinstance(content, str) and content:
                    self.completion_chars += len(content)
                    self.first_token_seen = True
                if delta.get("reasoning_content") or delta.get("reasoning"):
                    self.first_token_seen = True
                if delta.get("tool_calls"):
                    self.first_token_seen = True


def parse_usage_timings(payload: Any) -> tuple[dict, dict]:
    if not isinstance(payload, dict):
        return {}, {}
    usage = payload.get("usage")
    timings = payload.get("timings")
    return (usage if isinstance(usage, dict) else {},
            timings if isinstance(timings, dict) else {})


def read_gpu_samples() -> list[dict[str, Any]]:
    """Le VRAM/uso/temperatura/potencia por GPU. Lista vazia se nvidia-smi falhar."""
    cmd = ["nvidia-smi",
           "--query-gpu=index,name,memory.used,memory.total,utilization.gpu,"
           "temperature.gpu,power.draw",
           "--format=csv,noheader,nounits"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except Exception:
        return []
    if r.returncode != 0:
        return []
    out = []
    for line in r.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 7:
            continue
        try:
            idx = int(parts[0])
        except ValueError:
            continue
        name = ",".join(parts[1:-5]).strip()
        used, total, util, temp, power = parts[-5:]
        out.append({
            "gpu_index": idx,
            "gpu_name": name,
            "vram_used_mib": _num(used),
            "vram_total_mib": _num(total),
            "util_pct": _num(util),
            "temp_c": _num(temp),
            "power_w": _num(power),
        })
    return out


def _num(value: str) -> float | int | None:
    value = (value or "").strip()
    if not value or value.lower() in ("n/a", "[n/a]", "[not supported]"):
        return None
    try:
        f = float(value)
    except ValueError:
        return None
    return int(f) if f.is_integer() else f


def read_cache_slots(port: int) -> list[dict]:
    """Le `/slots` do llama.cpp; lista vazia para `strata`/erros."""
    try:
        r = httpx.get(f"http://127.0.0.1:{int(port)}/slots", timeout=2.0)
    except Exception:
        return []
    if r.status_code != 200:
        return []
    try:
        data = r.json()
    except (ValueError, TypeError):
        return []
    slots = data if isinstance(data, list) else [data]
    return [s for s in slots
            if isinstance(s, dict) and isinstance(s.get("n_ctx"), int)]


def read_park(port: int) -> dict | None:
    """Le `/park` do serve/server.py do maya (Inkling 2 com IK2_PARK): as conversas guardadas pelo motor e o cache
    por sessao do opencode. None para motores sem a rota (llama.cpp, strata) ou erro."""
    try:
        r = httpx.get(f"http://127.0.0.1:{int(port)}/park", timeout=2.0)
    except Exception:
        return None
    if r.status_code != 200:
        return None
    try:
        data = r.json()
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) and data.get("engine") else None


async def sampler(store, cfg: dict, sched=None):
    """Amostra GPU/RAM e a ocupacao do KV a cada `telemetry.sample_interval_s`."""
    tel = cfg.get("telemetry") or {}
    interval = max(0.5, float(tel.get("sample_interval_s", 2.0)))
    sample_gpu = bool((cfg.get("gpu") or {}).get("check", False))
    retention_samples = float(tel.get("samples_retention_days", 14)) * 86400
    history_days = float(tel.get("history_retention_days", 0))   # 0 = guarda tudo (dashboard "all time")
    retention_history = history_days * 86400 if history_days > 0 else None
    last_purge = 0.0
    while True:
        t0 = time.monotonic()
        gpus = await asyncio.to_thread(read_gpu_samples) if sample_gpu else []
        ram = psutil.virtual_memory()
        now = time.time()
        with contextlib.suppress(Exception):
            store.record_samples(now, gpus, ram)
        if sched is not None and getattr(sched, "state", None) == "ready" \
                and getattr(sched, "current", None):
            model = sched.current
            port = ((getattr(sched, "models", {}) or {}).get(model) or {}).get("port")
            if port:
                slots = await asyncio.to_thread(read_cache_slots, int(port))
                for slot in slots:
                    with contextlib.suppress(Exception):
                        store.record_cache_sample(now, model, slot)
                park = await asyncio.to_thread(read_park, int(port))
                sched.park_live = {"model": model, "ts": now, "data": park} if park else None
        elif sched is not None:
            sched.park_live = None
        if now - last_purge > 300:
            with contextlib.suppress(Exception):
                store.purge(samples_before=now - retention_samples,
                            history_before=(now - retention_history) if retention_history else None)
            last_purge = now
        await asyncio.sleep(max(0.2, interval - (time.monotonic() - t0)))


def tail_lines(path: str | Path, n: int = 200, max_bytes: int = 2_000_000) -> list[str]:
    """Ultimas `n` linhas de um arquivo, lendo no maximo `max_bytes` do fim."""
    p = Path(path)
    try:
        with p.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - max_bytes)
            f.seek(start)
            data = f.read().decode("utf-8", "replace")
    except (FileNotFoundError, OSError):
        return []
    lines = data.splitlines()
    if start > 0 and lines:
        lines = lines[1:]          # primeira linha pode estar cortada
    return lines[-max(1, n):]


def pct(values, p: float) -> float | None:
    """Percentil por posto (nearest-rank), ignorando None."""
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    k = max(0, min(len(vals) - 1, int(math.ceil((p / 100.0) * len(vals))) - 1))
    return vals[k]
