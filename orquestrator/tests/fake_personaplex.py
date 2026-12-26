#!/usr/bin/env python3
"""PersonaPlex falso para os testes do scheduler (sem GPU, sem modelo).

Uso (o scheduler chama exatamente assim):
    fake_personaplex.py start|stop --scheduler

Variaveis: FAKE_PLEX_PORT, FAKE_PLEX_PID, FAKE_PLEX_LOG.
O `start` sobe `http.server` num processo separado e grava o PID; `stop`
derruba o processo. Registra cada acao no log para provar que o scheduler
parou a voz antes de carregar o LLM sem chamar /admin/stop|/admin/load.
"""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

def _env(key: str, default: str | None = None) -> str | None:
    """Per-backend env first (FAKE_PLEX_PORT_ALPHA), then legacy FAKE_PLEX_PORT.

    The scheduler invokes whatever script path the backend config points to;
    tests copy this file to `fake-alpha`/`fake-beta` and set suffixed env vars.
    """
    stem = Path(sys.argv[0]).stem
    suffix = stem[5:].upper() if stem.startswith("fake-") and len(stem) > 5 else ""
    if suffix:
        value = os.environ.get(f"FAKE_PLEX_{key}_{suffix}")
        if value is not None:
            return value
    return os.environ.get(f"FAKE_PLEX_{key}", default)


PORT = int(_env("PORT", "0"))
PID = Path(_env("PID", ""))
LOG = Path(_env("LOG", ""))


def note(action: str):
    with LOG.open("a") as f:
        f.write(f"{action} {' '.join(sys.argv[2:]) or '-'} {time.time():.3f}\n")


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def wait_health(timeout: float = 15) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/", timeout=1) as r:
                if r.status == 200:
                    return True
        except OSError:
            time.sleep(0.25)
    return False


def start() -> int:
    note("START")
    if PID.exists():
        try:
            pid = int(PID.read_text())
            if alive(pid):
                print("ja rodando")
                return 0
        except ValueError:
            pass
    proc = subprocess.Popen(
        [sys.executable, "-m", "http.server", str(PORT), "--bind", "127.0.0.1"],
        cwd="/tmp", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    PID.write_text(str(proc.pid))
    if not wait_health():
        proc.terminate()
        print("nao subiu", file=sys.stderr)
        return 1
    print(f"fake personaplex em {PORT} pid {proc.pid}")
    return 0


def stop() -> int:
    note("STOP")
    pid = None
    try:
        pid = int(PID.read_text())
    except (OSError, ValueError):
        pass
    if pid and alive(pid):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
        for _ in range(80):
            if not alive(pid):
                break
            time.sleep(0.1)
        if alive(pid):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
    PID.unlink(missing_ok=True)
    for _ in range(80):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/", timeout=0.2)
        except OSError:
            break
        time.sleep(0.1)
    print("fake personaplex parado")
    return 0


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    if action == "start":
        sys.exit(start())
    if action == "stop":
        sys.exit(stop())
    print(f"acao desconhecida: {action}", file=sys.stderr)
    sys.exit(2)
