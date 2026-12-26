"""Adapters dos harnesses: Claude Code (TUI), OpenCode (TUI + API) e planner local.

A resposta e sempre lida da fonte de verdade do harness:
- Claude: transcript JSONL em ~/.claude/projects/*/<uuid>.jsonl
- OpenCode: `session export` da sessao criada no servidor dedicado
- local: resposta HTTP do agendador
Nunca usamos `claude -p/--print` nem `opencode* run`.
"""
from __future__ import annotations

import glob
import contextlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent


class HarnessError(RuntimeError):
    pass


class HarnessUnavailable(HarnessError):
    pass


class HarnessDisabled(HarnessError):
    pass


class HarnessTimeout(HarnessError):
    pass


@dataclass
class Prepared:
    harness: str
    kind: str | None
    args: list[str]
    env: dict[str, str]
    session_id: str | None = None
    transcript_path: str | None = None
    since: int = 0
    meta: dict[str, Any] = field(default_factory=dict)
    server: "OpenCodeServer | None" = None


@dataclass
class Answer:
    text: str
    model: str | None = None
    effort: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cost_usd: float | None = None
    stop_reason: str | None = None
    transcript_path: str | None = None


def parse_model_ref(value: str) -> dict:
    """`provider/model#variant` -> {providerID, id, variant} (formato da API v2)."""
    provider, _, rest = value.partition("/")
    mid, _, variant = rest.partition("#")
    out = {"providerID": provider, "id": mid or value}
    if variant:
        out["variant"] = variant
    return out


def format_model_ref(value: dict | None) -> str | None:
    if not isinstance(value, dict):
        return None
    mid = value.get("id") or value.get("model")
    provider = value.get("providerID")
    variant = value.get("variant")
    if not mid:
        return None
    base = f"{provider}/{mid}" if provider else mid
    return f"{base}#{variant}" if variant else base


class ClaudeHarness:
    name = "claude"
    kind = "claude"

    def prepare(self, cwd: str, consult_id: str, spec: dict) -> Prepared:
        sid = str(uuid.uuid4())
        model = spec.get("model") or "claude-opus-5-5"
        effort = spec.get("effort") or "max"
        args = [
            "--model", model,
            "--effort", effort,
            "--session-id", sid,
            "--tools", "Read,Grep,Glob,LS",
            "--allowedTools", "Read,Grep,Glob,LS",
            "--append-system-prompt",
            "Consultor somente leitura. Nao edite arquivos. Responda em portugues e cite caminhos.",
        ]
        return Prepared(
            harness=self.name, kind=self.kind, args=args,
            env={"ORQ_CONSULT_ID": consult_id}, session_id=sid,
            meta={"model": model, "effort": effort, "cwd": cwd},
        )

    def _path(self, prepared: Prepared) -> Path | None:
        sid = prepared.session_id
        if not sid:
            return None
        hits = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{sid}.jsonl"))
        return Path(hits[0]) if hits else None

    def mark_start(self, prepared: Prepared):
        p = self._path(prepared)
        if p and p.exists():
            prepared.transcript_path = str(p)
            prepared.since = p.stat().st_size

    def read_answer(self, prepared: Prepared) -> Answer:
        p = self._path(prepared)
        if not p or not p.exists():
            raise HarnessError("transcript do Claude ainda nao existe")
        prepared.transcript_path = str(p)
        offset = prepared.since if prepared.since <= p.stat().st_size else 0
        with p.open("rb") as f:
            f.seek(offset)
            data = f.read().decode("utf-8", "replace")
        entries = []
        for line in data.splitlines():
            try:
                entries.append(json.loads(line))
            except (ValueError, TypeError):
                continue
        if not entries:
            return Answer(text="", transcript_path=str(p), model=prepared.meta.get("model"),
                          effort=prepared.meta.get("effort"))

        users = [i for i, e in enumerate(entries) if e.get("type") == "user"]
        start = users[-1] + 1 if users else 0
        assts = [e for e in entries[start:] if e.get("type") == "assistant"]
        by_id: dict[str, dict] = {}
        for e in assts:
            m = e.get("message") or {}
            key = m.get("id") or e.get("uuid") or str(id(e))
            by_id[key] = e          # a ultima entrada do mesmo id vence
        candidates = []
        for e in by_id.values():
            m = e.get("message") or {}
            parts = [p for p in (m.get("content") or [])
                     if isinstance(p, dict) and p.get("type") == "text"]
            text = "\n".join(p.get("text", "") for p in parts).strip()
            if text:
                candidates.append((e, text))
        if not candidates:
            return Answer(text="", transcript_path=str(p),
                          model=prepared.meta.get("model"),
                          effort=prepared.meta.get("effort"))
        entry, text = candidates[-1]
        message = entry.get("message") or {}
        usage = message.get("usage") or {}
        inp = usage.get("input_tokens") or 0
        cache_read = usage.get("cache_read_input_tokens") or 0
        cache_write = usage.get("cache_creation_input_tokens") or 0
        return Answer(
            text=text,
            model=message.get("model") or prepared.meta.get("model"),
            effort=entry.get("effort") or prepared.meta.get("effort"),
            prompt_tokens=inp + cache_read + cache_write,
            completion_tokens=usage.get("output_tokens"),
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            cost_usd=None,
            stop_reason=message.get("stop_reason"),
            transcript_path=str(p),
        )

    def close(self, prepared: Prepared):
        return


class OpenCodeServer:
    """Servidor OpenCode dedicado a uma consulta (modelo e permissoes fixos)."""

    def __init__(self, cwd: str, spec: dict, state_dir: str | Path, consult_id: str):
        self.cwd = cwd
        self.spec = spec
        self.state_dir = Path(state_dir)
        self.consult_id = consult_id
        self.model = spec.get("model") or "opencode-go/deepseek-v4.1-flash#max"
        self.port = _free_port()
        self.password = secrets.token_urlsafe(24)
        self.url = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen | None = None
        self.log_path = self.state_dir / "logs" / f"opencode-{consult_id}.log"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.env = self._env()
        self.config_content = self._config_content()

    def _env(self) -> dict[str, str]:
        env = {**os.environ}
        path = env.get("PATH", "")
        extra = [os.path.expanduser("~/.opencode/bin"), os.path.expanduser("~/.local/bin")]
        env["PATH"] = ":".join([p for p in extra if p not in path.split(":")] + [path])
        env["OPENCODE_PASSWORD"] = self.password
        return env

    def _config_content(self) -> str:
        return json.dumps({
            "model": self.model,
            "agent": {"build": {
                "steps": int(self.spec.get("steps", 12)),
                "permission": {
                    "edit": "deny", "shell": "deny", "task": "deny",
                    "webfetch": "deny", "websearch": "deny",
                    "external_directory": "deny",
                },
            }},
        }, separators=(",", ":"))

    def start(self):
        exe = shutil.which("opencode2") or shutil.which("opencode") or \
            os.path.expanduser("~/.opencode/bin/opencode2")
        if not Path(exe).exists():
            raise HarnessUnavailable("opencode2 nao encontrado no PATH")
        env = {**self.env, "OPENCODE_CONFIG_CONTENT": self.config_content}
        log = self.log_path.open("ab")
        pdeathsig = ROOT / "bin" / "orq-exec-pdeathsig"
        cmd = [sys.executable, str(pdeathsig), exe, "serve", "--hostname", "127.0.0.1",
               "--port", str(self.port)]
        if not pdeathsig.exists():
            cmd = [exe, "serve", "--hostname", "127.0.0.1", "--port", str(self.port)]
        try:
            self.proc = subprocess.Popen(
                cmd, cwd=self.cwd, env=env, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True)
        finally:
            log.close()
        deadline = time.time() + 25
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise HarnessError(f"servidor OpenCode morreu; veja {self.log_path}")
            try:
                httpx.get(self.url + "/", timeout=1.0)
                return
            except httpx.HTTPError:
                time.sleep(0.25)
        raise HarnessTimeout(f"servidor OpenCode nao ficou pronto; veja {self.log_path}")

    def cli(self, args: list[str], timeout: float = 120.0) -> str:
        exe = shutil.which("opencode2") or shutil.which("opencode") or \
            os.path.expanduser("~/.opencode/bin/opencode2")
        p = subprocess.run([exe, "--server", self.url, *args], cwd=self.cwd,
                           env={**self.env, "OPENCODE_CONFIG_CONTENT": self.config_content},
                           capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            msg = (p.stderr or p.stdout or "").strip()
            raise HarnessError(f"opencode2 {' '.join(args[:3])} falhou: {msg[:600]}")
        return p.stdout

    def create_session(self, title: str, agent: str = "build") -> str:
        ref = parse_model_ref(self.model)
        body = {"title": title, "model": ref, "agent": agent}
        out = self.cli(["api", "POST", "/api/session", "-d", json.dumps(body)])
        try:
            d = json.loads(out)
            return d["data"]["id"]
        except (ValueError, KeyError, TypeError) as e:
            raise HarnessError(f"resposta inesperada ao criar sessao OpenCode: {out[:500]!r}") from e

    def export_session(self, sid: str) -> dict:
        out = self.cli(["session", "export", sid], timeout=180)
        try:
            d = json.loads(out)
        except (ValueError, TypeError) as e:
            raise HarnessError(f"export da sessao OpenCode nao e JSON: {out[:500]!r}") from e
        if not isinstance(d, dict):
            raise HarnessError("export da sessao OpenCode em formato inesperado")
        return d

    def wait_idle(self, sid: str, timeout_s: float = 60.0) -> bool:
        try:
            self.cli(["api", "POST", f"/api/experimental/session/{sid}/wait"],
                     timeout=timeout_s)
            return True
        except (HarnessError, subprocess.TimeoutExpired):
            return False

    def close(self):
        if self.proc is None:
            return
        with contextlib.suppress(Exception):
            self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(Exception):
                self.proc.kill()
            with contextlib.suppress(Exception):
                self.proc.wait(5)
        self.proc = None


class OpenCodeHarness:
    name = "opencode"
    kind = "opencode"

    def __init__(self, state_dir: str | Path):
        self.state_dir = state_dir

    def prepare(self, cwd: str, consult_id: str, spec: dict) -> Prepared:
        server = OpenCodeServer(cwd, spec, self.state_dir, consult_id)
        server.start()
        try:
            sid = server.create_session(f"orq-{consult_id}")
        except BaseException:
            server.close()
            raise
        return Prepared(
            harness=self.name, kind=self.kind,
            args=["--server", server.url, "--session", sid],
            # O `agent start` do herdr ignora o PATH da aba e executa o binario canonico
            # pelo PATH do servidor; por isso a senha precisa ir no env da aba. E local,
            # aleatoria e vive so durante a consulta (limitacao conhecida).
            env={"OPENCODE_PASSWORD": server.password,
                 "OPENCODE_CONFIG_CONTENT": server.config_content,
                 "PATH": server.env["PATH"]},
            session_id=sid, server=server,
            meta={"model": spec.get("model"), "cwd": cwd, "server_url": server.url},
        )

    def mark_start(self, prepared: Prepared):
        prepared.since = 0

    def read_answer(self, prepared: Prepared) -> Answer:
        if prepared.server is None or not prepared.session_id:
            raise HarnessError("sessao OpenCode nao preparada")
        prepared.server.wait_idle(prepared.session_id, timeout_s=30)
        data = prepared.server.export_session(prepared.session_id)
        info = data.get("info") or {}
        messages = data.get("messages") or []
        candidates = []
        for m in messages:
            if m.get("type") != "assistant":
                continue
            parts = [p for p in (m.get("content") or [])
                     if isinstance(p, dict) and p.get("type") == "text"]
            text = "\n".join(p.get("text", "") for p in parts).strip()
            if text:
                candidates.append((m, text))
        if not candidates:
            raise HarnessError("sessao OpenCode terminou sem texto de resposta")
        m, text = candidates[-1]
        tokens = info.get("tokens") or {}
        cache = tokens.get("cache") or {}
        return Answer(
            text=text,
            model=format_model_ref(info.get("model")) or prepared.meta.get("model"),
            effort=(info.get("model") or {}).get("variant") if isinstance(info.get("model"), dict) else None,
            prompt_tokens=tokens.get("input"),
            completion_tokens=tokens.get("output"),
            cache_read_tokens=cache.get("read"),
            cache_write_tokens=cache.get("write"),
            cost_usd=info.get("cost"),
            stop_reason=m.get("finish"),
            transcript_path=None,
        )

    def close(self, prepared: Prepared):
        if prepared.server is not None:
            prepared.server.close()
            prepared.server = None


class LocalHarness:
    name = "local"
    kind = None

    def __init__(self, scheduler_url: str):
        self.scheduler_url = scheduler_url.rstrip("/")

    def run(self, prompt: str, spec: dict, timeout_s: float = 1800.0) -> Answer:
        body = {
            "model": spec.get("model") or "Inkling-2-Mini (UD-Q4_K_XL)",
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "max_tokens": 8192,
            "temperature": 0.7,
            "reasoning_effort": "xhigh",
        }
        try:
            r = httpx.post(self.scheduler_url + "/v1/chat/completions", json=body,
                           timeout=httpx.Timeout(timeout_s, connect=10.0))
        except httpx.HTTPError as e:
            raise HarnessUnavailable(f"agendador nao respondeu: {e!r}") from e
        if r.status_code == 503:
            try:
                msg = r.json()["error"]["message"]
            except Exception:
                msg = r.text[:500]
            raise HarnessDisabled(msg)
        if r.status_code != 200:
            raise HarnessError(f"agendador HTTP {r.status_code}: {r.text[:500]}")
        data = r.json()
        msg = ((data.get("choices") or [{}])[0].get("message") or {})
        text = (msg.get("content") or msg.get("reasoning_content") or "").strip()
        usage = data.get("usage") or {}
        cache = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        return Answer(
            text=text,
            model=spec.get("model") or "Inkling-2-Mini (UD-Q4_K_XL)",
            effort="xhigh",
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            cache_read_tokens=cache or usage.get("cache_read_input_tokens"),
            cache_write_tokens=usage.get("cache_creation_input_tokens"),
            cost_usd=None,
            stop_reason=msg.get("finish_reason"),
        )


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
