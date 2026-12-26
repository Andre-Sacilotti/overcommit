"""Voz local gerenciada pelo agendador: varios backends na mesma porta 8998.

O scheduler e dono das GPUs; a voz (qualquer backend) e exclusiva com o LLM.
Um unico backend de voz fica no ar por vez:

- `personaplex` (default): full-duplex PersonaPlex/Moshi, GPU 1.
- `turnbased`: Voxtral-Small-24B Q4_K_M + Kokoro-82M, HTTP turn-based, 2 GPUs.
- `nemotron`: placeholder para o Nemotron VoiceChat 11B (script ainda nao
  instalado; `enabled: false`).

API principal:
- `start(backend=None)`: sobe o backend pedido (ou o `default_backend`),
  parando o backend ativo antes. Exige o LLM ocioso (409 se houver pedido
  em voo/fila) e para o LLM ocioso antes de subir a voz.
- `stop()`: para todos os backends de voz ativos e **nao** recarrega o LLM.
- `stop_for_llm()`: chamado antes de qualquer pedido de texto; para a voz
  ativa e devolve True.
- `status()`: mantem os campos antigos (`running`, `pid`, `port`, `health`,
  `llm`, `swap`) e adiciona `backend`, `default_backend`, `backend_info` e
  `backends` (running/health/script/pid por backend).

Os scripts rodam com `--scheduler`/`--no-llm`: nunca chamam `/admin/stop` nem
`/admin/load`; quem manda no LLM e o agendador. O formato antigo (bloco flat
`script`/`health_path`/`pid_file`) continua aceito e vira um backend unico.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import psutil


class PersonaPlexError(RuntimeError):
    pass


class PersonaPlexBusy(PersonaPlexError):
    """Ha pedido de LLM em voo/fila (ou carga em andamento): nao da para trocar agora."""


class PersonaPlexUnknownBackend(PersonaPlexError):
    """Backend de voz nao existe no mapa `personaplex.backends`."""


class PersonaPlexUnavailable(PersonaPlexError):
    """Backend existe mas esta desabilitado ou ainda nao foi instalado."""


def _port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _expand(path: str | os.PathLike[str], base: Path) -> Path:
    p = Path(os.path.expanduser(str(path)))
    return p if p.is_absolute() else (base / p)


@dataclass
class VoiceBackend:
    name: str
    script: Path
    pid_file: Path
    health_path: str = "/"
    start_timeout_s: float = 300.0
    stop_timeout_s: float = 120.0
    enabled: bool = True
    label: str = ""
    mode: str = "full-duplex"
    protocol: str = ""
    language: str = ""
    tools: bool = False
    note: str = ""

    def info(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label or self.name,
            "enabled": self.enabled,
            "script": str(self.script),
            "health_path": self.health_path,
            "pid_file": str(self.pid_file),
            "start_timeout_s": self.start_timeout_s,
            "stop_timeout_s": self.stop_timeout_s,
            "mode": self.mode,
            "protocol": self.protocol,
            "language": self.language,
            "tools": self.tools,
            "note": self.note,
        }


class PersonaPlexManager:
    def __init__(self, cfg: dict, sched):
        # `sched` e o Scheduler; usamos apenas a API publica + stop_idle_llm.
        self.cfg = cfg or {}
        self.sched = sched
        self.lock = asyncio.Lock()
        self.last_error: str | None = None
        self.last_action: str | None = None
        self.last_action_s: float | None = None
        self._starting_since: float | None = None
        self._active_hint: str | None = None

        self.host = str(self.cfg.get("host") or "127.0.0.1")
        self.port = int(self.cfg.get("port") or 8998)
        base = Path(getattr(self.sched, "config_dir", "") or Path.cwd())
        self.backends: dict[str, VoiceBackend] = self._parse_backends(base)
        default = str(self.cfg.get("default_backend") or "").strip()
        if default and default not in self.backends:
            self.backends[default] = self._backend_from_dict(default, {}, self.cfg, base)
        self.default_backend = default or (next(iter(self.backends)) if self.backends else "personaplex")
        if self.default_backend not in self.backends:
            self.backends[self.default_backend] = self._backend_from_dict(
                self.default_backend, {}, self.cfg, base)

    # ------------------------------------------------------------------ config
    def _parse_backends(self, base: Path) -> dict[str, VoiceBackend]:
        raw = self.cfg.get("backends")
        out: dict[str, VoiceBackend] = {}
        if isinstance(raw, dict) and raw:
            for name, item in raw.items():
                if isinstance(item, dict):
                    # Nested backends are self-contained: do not inherit the
                    # default backend's script/pid via the legacy top-level keys.
                    out[str(name)] = self._backend_from_dict(str(name), item, {}, base)
        if out:
            return out
        # Compatibilidade com o formato flat antigo: um backend unico.
        name = str(self.cfg.get("backend") or "personaplex")
        return {name: self._backend_from_dict(name, {}, self.cfg, base)}

    def _backend_from_dict(self, name: str, raw: dict, top: dict, base: Path) -> VoiceBackend:
        def pick(key, default=None):
            if key in raw and raw[key] is not None:
                return raw[key]
            if key in top and top[key] is not None:
                return top[key]
            return default

        script = pick("script")
        pid_file = pick("pid_file") or f"~/.local/state/orquestrator/{name}.pid"
        health = str(pick("health_path") or "/")
        if not health.startswith("/"):
            health = "/" + health
        return VoiceBackend(
            name=name,
            script=_expand(script, base) if script else base / "missing-voice-backend.sh",
            pid_file=_expand(pid_file, base),
            health_path=health,
            start_timeout_s=float(pick("start_timeout_s") or 300),
            stop_timeout_s=float(pick("stop_timeout_s") or 120),
            enabled=bool(pick("enabled", True)),
            label=str(pick("label") or name),
            mode=str(pick("mode") or "full-duplex"),
            protocol=str(pick("protocol") or ""),
            language=str(pick("language") or ""),
            tools=bool(pick("tools", False)),
            note=str(pick("note") or ""),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled"))

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    def backend_names(self) -> list[str]:
        return list(self.backends)

    def get_backend(self, name: str | None = None) -> VoiceBackend:
        if not name:
            name = self.default_backend
        name = str(name).strip()
        if name in self.backends:
            return self.backends[name]
        low = name.lower()
        for key, item in self.backends.items():
            if key.lower() == low:
                return item
        raise PersonaPlexUnknownBackend(
            f"backend de voz desconhecido: {name!r}; disponiveis: {list(self.backends)}")

    # Campos antigos: apontam para o backend ativo (ou o default).
    def _current_backend(self) -> VoiceBackend:
        name = self._active_name_sync() or self.default_backend
        return self.get_backend(name)

    @property
    def script(self) -> Path:
        return self._current_backend().script

    @property
    def pid_file(self) -> Path:
        return self._current_backend().pid_file

    @property
    def health_path(self) -> str:
        return self._current_backend().health_path

    @property
    def start_timeout_s(self) -> float:
        return self._current_backend().start_timeout_s

    @property
    def stop_timeout_s(self) -> float:
        return self._current_backend().stop_timeout_s

    # ------------------------------------------------------------------ estado
    def _pid(self, backend: VoiceBackend) -> int | None:
        try:
            pid = int(backend.pid_file.read_text().strip())
        except (OSError, ValueError):
            return None
        try:
            psutil.Process(pid)
        except psutil.Error:
            return None
        return pid

    def _pid_listens(self, pid: int, port: int | None = None) -> bool:
        """True se `pid` tem um socket LISTEN na porta compartilhada (8998).

        Um pidfile vivo em outra porta (ex.: laboratorio do Nemotron na 8997)
        nao pode ser confundido com o backend ativo da 8998.
        """
        want = self.port if port is None else port
        try:
            proc = psutil.Process(pid)
            conns = getattr(proc, "connections", None) or getattr(proc, "net_connections")
            for conn in conns(kind="inet"):
                if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == want:
                    return True
        except (psutil.Error, OSError, AttributeError):
            return False
        return False

    def _active_name_sync(self) -> str | None:
        if not _port_open(self.host, self.port):
            return None
        for name, backend in self.backends.items():
            pid = self._pid(backend)
            if pid is not None and self._pid_listens(pid):
                return name
        if _port_open(self.host, self.port):
            return self._active_hint or self.default_backend
        return None

    def running_sync(self, backend: str | None = None) -> bool:
        """Checagem barata (sem HTTP): pidfile vivo na 8998 ou porta TCP aberta."""
        if backend:
            b = self.get_backend(backend)
            pid = self._pid(b)
            return (pid is not None and self._pid_listens(pid)) or (
                self._active_name_sync() == b.name and _port_open(self.host, self.port))
        return self._active_name_sync() is not None

    def _backend_snapshot(self, backend: VoiceBackend, active: str | None) -> dict[str, Any]:
        pid = self._pid(backend)
        listening = pid is not None and self._pid_listens(pid)
        running = listening or (active == backend.name)
        return {
            **backend.info(),
            "running": running,
            "active": active == backend.name,
            "pid": pid if running else None,
            "pid_file_pid": pid,
            "health": None,   # preenchido por status()
        }

    def snapshot(self) -> dict:
        active = self._active_name_sync()
        current = self.get_backend(active or self.default_backend)
        return {
            "enabled": self.enabled,
            "backend": active,
            "default_backend": self.default_backend,
            "running": active is not None,
            "pid": self._pid(current) if active else None,
            "port": self.port,
            "url": self.url,
            "starting": self._starting_since is not None,
            "last_action": self.last_action,
            "last_action_s": self.last_action_s,
            "last_error": self.last_error,
            "backend_info": current.info(),
            "backends": {
                name: self._backend_snapshot(b, active) for name, b in self.backends.items()
            },
        }

    async def health(self, backend: str | None = None) -> int | None:
        try:
            b = self.get_backend(backend)
            async with httpx.AsyncClient(timeout=2.0) as client:
                r = await client.get(f"http://{self.host}:{self.port}{b.health_path}")
                return r.status_code
        except (httpx.HTTPError, PersonaPlexError):
            return None

    async def status(self) -> dict:
        st = self.snapshot()
        active = st["backend"]
        st["health"] = await self.health(active or self.default_backend) if st["running"] else None
        info = self.get_backend(active or self.default_backend).info()
        st["backend_info"] = info
        for name in st["backends"]:
            st["backends"][name]["health"] = st["health"] if name == active else None
        llm_inflight = sum(self.sched.inflight.values())
        st["llm"] = {
            "state": self.sched.state,
            "current": self.sched.current,
            "inflight": llm_inflight,
            "waiting": len(self.sched.waiters),
        }
        st["swap"] = "exclusive"
        return st

    # ------------------------------------------------------------------ helpers
    async def _wait_up(self, backend: VoiceBackend, timeout: float | None = None) -> None:
        deadline = time.monotonic() + (timeout or backend.start_timeout_s)
        while time.monotonic() < deadline:
            if await self.health(backend.name) == 200:
                return
            await asyncio.sleep(0.5)
        raise PersonaPlexError(
            f"backend {backend.name} nao respondeu em {self.url}{backend.health_path} "
            f"apos {int(timeout or backend.start_timeout_s)}s")

    async def _wait_down(self, timeout: float | None = None) -> None:
        deadline = time.monotonic() + (timeout or 120.0)
        while time.monotonic() < deadline:
            if not self.running_sync() and await self.health() is None:
                return
            await asyncio.sleep(0.5)
        raise PersonaPlexError(
            f"a voz nao liberou {self.host}:{self.port} apos {int(timeout or 120.0)}s")

    async def _run_script(self, backend: VoiceBackend, action: str, timeout: float) -> None:
        script = backend.script
        if not script.is_file():
            raise PersonaPlexUnavailable(
                f"backend {backend.name} ainda nao instalado: script nao encontrado: {script}")
        self.sched.emit("personaplex_script", backend=backend.name, action=action)
        log_path = Path(self.sched.state_dir) / "logs" / "voice-script.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # stdout/stderr vao para arquivo (nao para um pipe): o servidor e
        # iniciado com setsid e pode herdar descritores; com PIPE o communicate()
        # pode esperar EOF de um neto e estourar o timeout mesmo com a voz no ar.
        log = open(log_path, "ab")
        log.write(f"\n===== {time.strftime('%F %T')} {script} {action} --scheduler "
                  f"backend={backend.name}\n".encode())
        log.flush()
        run_start = log.tell()
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    str(script), action, "--scheduler",
                    stdout=log, stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True)
            except OSError as e:
                raise PersonaPlexError(f"falha ao executar {script}: {e}") from e
            try:
                await asyncio.wait_for(proc.wait(), timeout)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, 9)
                with contextlib.suppress(Exception):
                    await proc.wait()
                raise PersonaPlexError(f"{script} {action} nao terminou em {int(timeout)}s")
        finally:
            log.close()
        with open(log_path, "rb") as f:
            f.seek(run_start)
            tail = f.read().decode(errors="replace").strip().splitlines()[-12:]
        if proc.returncode != 0:
            msg = "\n".join(tail) or f"codigo {proc.returncode}"
            raise PersonaPlexError(
                f"backend {backend.name}: {script} {action} falhou (rc={proc.returncode}): {msg}")
        if tail:
            self.sched.emit("personaplex_script_ok", backend=backend.name, action=action,
                            tail=" | ".join(tail[-3:]))

    async def _busy_reason(self) -> str | None:
        lease = getattr(self.sched, "lease", None)
        if lease is not None:
            return f"GPU reservada para um job ({lease['holder']})"
        inflight = sum(self.sched.inflight.values())
        if inflight:
            return f"ha {inflight} pedido(s) de LLM em voo"
        if self.sched.waiters:
            return f"ha {len(self.sched.waiters)} pedido(s) de LLM na fila"
        if self.sched.state in ("starting", "stopping"):
            return f"o LLM esta {self.sched.state}"
        return None

    async def _stop_locked(self, backend: VoiceBackend) -> bool:
        pid = self._pid(backend)
        owns_port = pid is not None and self._pid_listens(pid)
        if not owns_port and not (
                self._active_name_sync() == backend.name and _port_open(self.host, self.port)):
            # pidfile morto: limpa lixo. Se o pid vive em outra porta (outro
            # laboratorio), nao mexe no pidfile nem no processo.
            if pid is None:
                backend.pid_file.unlink(missing_ok=True)
            return False
        await self._run_script(backend, "stop", backend.stop_timeout_s + 60)
        await self._wait_down(backend.stop_timeout_s)
        if self._active_hint == backend.name:
            self._active_hint = None
        return True

    # ------------------------------------------------------------------ acoes
    async def stop_for_llm(self) -> bool:
        """Para a voz ativa antes de um pedido de texto. Devolve True se parou algo.

        Erros sobem como PersonaPlexError: sem isso o LLM tentaria carregar com a
        GPU ocupada e falharia depois de 90 s.
        """
        if not self.enabled:
            return False
        if not self.running_sync() and self._starting_since is None:
            return False
        await self.stop()
        return True

    async def start(self, backend: str | None = None) -> dict:
        if not self.enabled:
            raise PersonaPlexError("voz local desabilitada na config do agendador")
        target = self.get_backend(backend)
        if not target.enabled:
            raise PersonaPlexUnavailable(
                f"backend {target.name} esta desabilitado na config"
                + (f": {target.note}" if target.note else ""))
        if not target.script.is_file():
            raise PersonaPlexUnavailable(
                f"backend {target.name} ainda nao instalado: script nao encontrado: {target.script}")

        async with self.lock:
            if self._active_name_sync() == target.name and await self.health(target.name) == 200:
                return await self.status()
            busy = await self._busy_reason()
            if busy:
                raise PersonaPlexBusy(f"nao da para subir a voz agora: {busy}")
            t0 = time.monotonic()
            self._starting_since = t0
            self.last_error = None
            self.last_action = f"start:{target.name}"
            try:
                # Um backend de voz por vez na porta compartilhada.
                for other in list(self.backends.values()):
                    if other.name == target.name:
                        continue
                    other_pid = self._pid(other)
                    if ((other_pid is not None and self._pid_listens(other_pid))
                            or (self._active_name_sync() == other.name
                                and _port_open(self.host, self.port))):
                        await self._stop_locked(other)
                active = self._active_name_sync()
                if active == target.name and await self.health(target.name) != 200:
                    await self._stop_locked(target)
                if self.sched.state != "stopped" or self.sched.current:
                    self.sched.emit("personaplex_stop_llm", backend=target.name,
                                    state=self.sched.state, current=self.sched.current)
                    await self.sched.stop_idle_llm(reason=f"personaplex:{target.name}")
                await self._run_script(target, "start", target.start_timeout_s + 60)
                await self._wait_up(target)
                self._active_hint = target.name
            except BaseException as e:
                if isinstance(e, asyncio.CancelledError):
                    raise
                # O script pode ter subido a voz e ainda assim o processo pai
                # falhar/expirar; confere a porta antes de declarar fracasso.
                if await self.health(target.name) == 200:
                    self._active_hint = target.name
                    self.sched.emit("personaplex_start_race", backend=target.name, error=str(e))
                else:
                    self.last_error = str(e)
                    self.sched.emit("personaplex_start_failed", backend=target.name,
                                    error=str(e), after_s=round(time.monotonic() - t0, 1))
                    raise
            finally:
                self._starting_since = None
                self.last_action_s = round(time.monotonic() - t0, 1)
            st = await self.status()
            self.sched.emit("personaplex_ready", backend=target.name, pid=st.get("pid"),
                            start_s=self.last_action_s)
            self.sched.gpu_clock.hold("voice")
            return st

    async def stop(self) -> dict:
        if not self.enabled:
            raise PersonaPlexError("voz local desabilitada na config do agendador")
        async with self.lock:
            t0 = time.monotonic()
            self.last_action = "stop"
            self.last_error = None
            stopped: list[str] = []
            try:
                for backend in list(self.backends.values()):
                    if await self._stop_locked(backend):
                        stopped.append(backend.name)
                await self._wait_down()
            except BaseException as e:
                if isinstance(e, asyncio.CancelledError):
                    raise
                self.last_error = str(e)
                self.sched.emit("personaplex_stop_failed", error=str(e))
                raise
            finally:
                self.last_action_s = round(time.monotonic() - t0, 1)
            st = await self.status()
            self.sched.emit("personaplex_stopped", backends=",".join(stopped),
                            after_s=self.last_action_s)
            self.sched.gpu_clock.release("voice")
            return st
