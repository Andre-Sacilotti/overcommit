"""Teto de clock das GPUs enquanto um modelo esta no ar (`policy.gpu_clock_cap_mhz`).

Medido em 28/11/2026 com o Inkling-2-Mini nas 2x RTX 3060: em ate 1500 MHz a geracao perde ~8%, o prefill
~3%, e a energia a mais com o modelo no teto cai ~35%. Limite de potencia rende menos (so a GPU0 chega nele).

`nvidia-smi -lgc` precisa de root: o agendador chama `sudo -n <helper> lock MHZ | reset`. O helper e o
sudoers (NOPASSWD so para ele) sao instalados por `bin/install-gpu-clock.sh`. Sem eles, `sudo -n` falha
na hora e vira um evento `gpu_clock_failed`; nada mais muda.

Quem segura o teto: o LLM depois de `ready` e a voz depois de `personaplex_ready`. Sem ninguem, o clock
volta ao normal (desktop e jogos sem limite). O lock e reaplicado a cada subida: com o persistence mode
desligado, uma GPU sem processos pode perder a configuracao entre um modelo e outro.
"""
from __future__ import annotations

import asyncio
from typing import Callable


class GpuClock:
    def __init__(self, cap_mhz, helper: str, emit: Callable[..., None]):
        self.cap = int(cap_mhz or 0)
        self.cmd = ["sudo", "-n", helper]
        self.emit = emit
        self.holders: set[str] = set()
        self.applied: bool | None = None   # None: desconhecido (a partida reseta um teto deixado para tras)
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()

    @property
    def enabled(self) -> bool:
        return self.cap > 0

    def hold(self, who: str) -> None:
        self.holders.add(who)
        self._kick(f"hold:{who}", force=True)

    def release(self, who: str) -> None:
        self.holders.discard(who)
        self._kick(f"release:{who}")

    def _kick(self, why: str, force: bool = False) -> None:
        if not self.enabled:
            return
        t = asyncio.get_running_loop().create_task(self.sync(why, force))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def sync(self, why: str, force: bool = False) -> None:
        """Aplica o estado que vale AGORA (lido dentro do lock): chamadas fora de ordem nao se atropelam."""
        if not self.enabled:
            return
        async with self._lock:
            want = bool(self.holders)
            if want == self.applied and not force:
                return
            args = ["lock", str(self.cap)] if want else ["reset"]
            try:
                p = await asyncio.create_subprocess_exec(
                    *self.cmd, *args,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                out, _ = await asyncio.wait_for(p.communicate(), 30)
                ok, msg = p.returncode == 0, out.decode(errors="replace").strip()
            except Exception as e:  # sem sudo, helper ausente, timeout: so registra
                ok, msg = False, repr(e)
            if ok:
                self.applied = want
            self.emit("gpu_clock" if ok else "gpu_clock_failed", action=args[0],
                      mhz=self.cap if want else None, why=why, holders=sorted(self.holders), out=msg[-300:])

    def snapshot(self) -> dict:
        return {"cap_mhz": self.cap or None, "holders": sorted(self.holders), "applied": self.applied}
