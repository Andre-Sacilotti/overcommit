"""Wrapper da CLI do herdr: JSON, erros tipados e o ciclo de vida de uma consulta.

Nunca inicia/para o servidor sozinho: se o herdr estiver fora do ar devolve
`HerdrUnavailable` com o comando exato para subir a sessao `orq`.
"""
from __future__ import annotations

import json
import contextlib
import os
import shutil
import signal
import subprocess
from pathlib import Path

HERDR_FALLBACK = "~/.local/bin/herdr"
PROMPT_NO_WAIT_TIMEOUT_S = 30.0


class HerdrError(RuntimeError):
    code = "herdr_error"

    def __init__(self, message: str, *, code: str | None = None, raw: str | None = None,
                 target: str | None = None):
        super().__init__(message)
        if code:
            self.code = code
        self.raw = raw or ""
        self.target = target

    def attach_hint(self, session: str | None = None) -> str:
        if session:
            return f"herdr session attach {session}"
        return "herdr (anexe a sessao corrente)"


class HerdrUnavailable(HerdrError):
    code = "herdr_unavailable"


class HerdrBlocked(HerdrError):
    code = "agent_blocked"


class HerdrNotReady(HerdrError):
    code = "agent_not_ready"


class HerdrStalled(HerdrError):
    code = "agent_prompt_stalled"


class HerdrTimeout(HerdrError):
    code = "timeout"


class HerdrNotFound(HerdrError):
    code = "not_found"


_ERR_MAP = {
    "agent_blocked": HerdrBlocked,
    "agent_not_ready": HerdrNotReady,
    "agent_prompt_stalled": HerdrStalled,
    "timeout": HerdrTimeout,
    "not_found": HerdrNotFound,
}
_CONNECTION_HINTS = (
    "no herdr server is running", "connection refused", "could not connect",
    "failed to connect", "connection reset", "broken pipe",
)


class Herdr:
    def __init__(self, session: str | None = None, bin_path: str | None = None,
                 cwd: str | None = None):
        self.bin = bin_path or shutil.which("herdr") or os.path.expanduser(HERDR_FALLBACK)
        self.socket_path = os.environ.get("HERDR_SOCKET_PATH")
        self.session = None if self.socket_path else (
            session or os.environ.get("HERDR_SESSION") or "orq")
        self.cwd = cwd or os.getcwd()
        env = {**os.environ}
        path = env.get("PATH", "")
        extra = [os.path.expanduser("~/.local/bin"), os.path.expanduser("~/.opencode/bin")]
        env["PATH"] = ":".join([p for p in extra if p not in path.split(":")] + [path])
        self.env = env

    # ------------------------------------------------------------------ base
    def _cmd(self, args: list[str]) -> list[str]:
        prefix = [self.bin]
        if self.session:
            prefix += ["--session", self.session]
        return prefix + [str(a) for a in args]

    def _error_from(self, exit_code: str, stdout: str, stderr: str,
                    target: str | None = None):
        raw = (stderr or "").strip() or (stdout or "").strip()
        message = raw
        err_code: str | None = None
        for blob in (stderr, stdout):
            try:
                d = json.loads(blob)
            except (ValueError, TypeError):
                continue
            if isinstance(d, dict):
                err = d.get("error") if isinstance(d.get("error"), dict) else d
                if isinstance(err, dict) and err.get("code"):
                    err_code = str(err["code"])
                    message = str(err.get("message") or raw)
                    break
        low = (raw or "").lower()
        strong_conn = any(h in low for h in _CONNECTION_HINTS)
        if err_code == "server_not_running" or strong_conn:
            return HerdrUnavailable(
                f"herdr nao respondeu na sessao {self.session or 'corrente'}: {message}. "
                f"Suba com: bin/orq herdr start",
                code="herdr_unavailable", raw=raw, target=target)
        code = err_code or exit_code
        cls = _ERR_MAP.get(code, HerdrError)
        return cls(message, code=code, raw=raw, target=target)

    def _run(self, args: list[str], timeout: float = 60.0) -> tuple[str, str]:
        try:
            p = subprocess.Popen(self._cmd(args), cwd=self.cwd, env=self.env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, start_new_session=True)
        except FileNotFoundError as e:
            raise HerdrUnavailable(f"binario do herdr nao encontrado: {self.bin}") from e
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as e:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(p.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                out, err = p.communicate(timeout=5)
            raise HerdrTimeout(f"herdr {args[0]} {args[1] if len(args) > 1 else ''} "
                               f"excedeu {timeout:.0f}s (processo encerrado)") from e
        if p.returncode != 0:
            raise self._error_from(str(p.returncode), out, err)
        return out, err

    def run_json(self, args: list[str], timeout: float = 60.0) -> dict:
        out, _ = self._run(args, timeout)
        try:
            d = json.loads(out)
        except (ValueError, TypeError) as e:
            raise HerdrError(f"saida nao-JSON do herdr: {out[:300]!r}", raw=out) from e
        return d if isinstance(d, dict) else {"result": d}

    def run_text(self, args: list[str], timeout: float = 60.0) -> str:
        out, _ = self._run(args, timeout)
        return out

    # ------------------------------------------------------------------ status
    def is_up(self) -> bool:
        try:
            self.run_json(["api", "snapshot"], timeout=10)
            return True
        except HerdrError:
            return False

    def status_server(self) -> str:
        return self.run_text(["status", "server"], timeout=15)

    def attach_hint(self) -> str:
        return f"herdr session attach {self.session}" if self.session else "herdr"

    # ------------------------------------------------------------------ layout
    def workspace_create(self, cwd: str, label: str, env: dict | None = None) -> dict:
        args = ["workspace", "create", "--cwd", str(cwd), "--label", label, "--no-focus"]
        for k, v in (env or {}).items():
            args += ["--env", f"{k}={v}"]
        d = self.run_json(args, timeout=120)
        r = d.get("result", {})
        return {
            "workspace_id": r["workspace"]["workspace_id"],
            "tab_id": r["tab"]["tab_id"],
            "pane_id": r["root_pane"]["pane_id"],
        }

    def tab_create(self, workspace_id: str, cwd: str, label: str,
                   env: dict | None = None) -> dict:
        args = ["tab", "create", "--workspace", workspace_id, "--cwd", str(cwd),
                "--label", label, "--no-focus"]
        for k, v in (env or {}).items():
            args += ["--env", f"{k}={v}"]
        d = self.run_json(args, timeout=120)
        r = d.get("result", {})
        return {"tab_id": r["tab"]["tab_id"], "pane_id": r["root_pane"]["pane_id"]}

    # ------------------------------------------------------------------ agentes
    def agent_start(self, name: str, kind: str, pane: str, args: list[str] | None = None,
                    timeout_ms: int = 120_000) -> dict:
        argv = ["agent", "start", name, "--kind", kind, "--pane", pane,
                "--timeout", str(int(timeout_ms))]
        if args:
            argv += ["--", *args]
        d = self.run_json(argv, timeout=timeout_ms / 1000 + 20)
        return d.get("result", {}).get("agent", {})

    def agent_prompt(self, target: str, text: str, wait: bool = True,
                     timeout_ms: int = 2_400_000) -> dict:
        argv = ["agent", "prompt", target, text]
        if wait:
            argv += ["--wait", "--timeout", str(int(timeout_ms))]
        timeout = (timeout_ms / 1000 + 20) if wait else PROMPT_NO_WAIT_TIMEOUT_S
        d = self.run_json(argv, timeout=timeout)
        return d.get("result", {}).get("agent", {})

    def agent_get(self, target: str) -> dict:
        d = self.run_json(["agent", "get", target], timeout=30)
        return d.get("result", {}).get("agent", {})

    def agent_list(self) -> list[dict]:
        d = self.run_json(["agent", "list"], timeout=30)
        r = d.get("result", {})
        if isinstance(r, list):
            return r
        return r.get("agents") or r.get("data") or []

    def agent_read(self, target: str, lines: int = 120) -> str:
        return self.run_text(["agent", "read", target, "--source", "recent-unwrapped",
                              "--lines", str(lines)], timeout=60)

    # ------------------------------------------------------------------ fechar
    def pane_close(self, pane_id: str):
        self.run_json(["pane", "close", pane_id], timeout=30)

    def tab_close(self, tab_id: str):
        self.run_json(["tab", "close", tab_id], timeout=30)

    def workspace_close(self, workspace_id: str):
        self.run_json(["workspace", "close", workspace_id], timeout=30)
