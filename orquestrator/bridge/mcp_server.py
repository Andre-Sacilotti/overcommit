#!/usr/bin/env python3
"""Servidor MCP (JSON-RPC 2.0 sobre stdio) da ponte orq.

Ferramentas: consult_planner, adversarial_review, consult_followup, consult_close,
consultants_status. O stdout e exclusivo do protocolo; logs vao para bridge.log.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orq.config import load_bridge_config            # noqa: E402
from orq.consultants import (                        # noqa: E402
    ConsultBlocked, ConsultBusy, ConsultDisabled, ConsultError,
    ConsultNotReady, ConsultTimeoutError, Consultants,
)

SERVER_NAME = "orq-bridge"
SERVER_VERSION = "0.1.0"
PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}

TOOLS = [
    {
        "name": "consult_planner",
        "description": (
            "Consulta um planejador externo (somente leitura) para uma tarefa dificil. "
            "consultant=auto usa a cadeia opus -> deepseek -> local, pulando desligados. "
            "No fim da cadeia, local devolve a instrucao para o omp usar `task` com "
            "agent=planner. Use antes de uma delegacao grande ou de uma decisao de "
            "arquitetura. Retorna o plano completo e o consult_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "consultant": {"type": "string",
                               "enum": ["auto", "opus", "deepseek", "local"],
                               "default": "auto"},
                "task": {"type": "string", "description": "Pedido de planejamento autocontido."},
                "context_files": {"type": "array", "items": {"type": "string"},
                                  "description": "Arquivos para incluir como contexto (relativos ao cwd)."},
                "cwd": {"type": "string", "description": "Diretorio do projeto (padrao: cwd do omp)."},
            },
            "required": ["task"],
        },
    },
    {
        "name": "adversarial_review",
        "description": (
            "Revisao adversarial somente leitura de uma mudanca. target=diff revisa a "
            "arvore de trabalho (git diff HEAD); target pode ser um caminho de arquivo "
            "ou uma descricao. Retorna achados com severidade, evidencia path:line, "
            "reproducao, correcao e veredito."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "default": "diff"},
                "focus": {"type": "string"},
                "cwd": {"type": "string"},
                "consultant": {"type": "string", "enum": ["auto", "deepseek"],
                               "default": "auto"},
            },
            "required": [],
        },
    },
    {
        "name": "consult_followup",
        "description": (
            "Continua uma consulta que ainda esta com a aba aberta. Use depois de "
            "resolver um bloqueio no herdr ou para pedir um detalhe. A consulta precisa "
            "ter sido criada ha menos de keep_open_s (padrao 10 min)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "consult_id": {"type": "string"},
                "message": {"type": "string"},
            },
            "required": ["consult_id", "message"],
        },
    },
    {
        "name": "consult_close",
        "description": "Fecha a aba/sessao de uma consulta e libera os recursos.",
        "inputSchema": {
            "type": "object",
            "properties": {"consult_id": {"type": "string"}},
            "required": ["consult_id"],
        },
    },
    {
        "name": "consultants_status",
        "description": (
            "Mostra os consultores ligados/desligados, a cadeia auto, o estado do "
            "herdr e as consultas recentes. Nao consome GPU."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class Bridge:
    def __init__(self, config_path: str, state_dir: str | None = None):
        self.cfg = load_bridge_config(config_path)
        self.state_dir = Path(state_dir or self.cfg["state_dir"]).expanduser()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.state_dir / "bridge.log"
        self.manager = Consultants(config_path, self.state_dir)
        self.out_lock = threading.Lock()
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)

    # ------------------------------------------------------------------ log
    def log(self, msg: str):
        try:
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%F %T')} {msg}\n")
        except OSError:
            pass

    # ------------------------------------------------------------------ protocolo
    def send(self, obj: dict):
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        with self.out_lock:
            sys.stdout.write(data + "\n")
            sys.stdout.flush()

    def reply(self, req_id, result: dict):
        self.send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def error(self, req_id, code: int, message: str, data=None):
        err = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        self.send({"jsonrpc": "2.0", "id": req_id, "error": err})

    def run(self):
        self.log("bridge iniciada")
        try:
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except (ValueError, TypeError):
                    self.error(None, -32700, "JSON invalido")
                    continue
                if not isinstance(msg, dict):
                    self.error(None, -32600, "requisicao invalida")
                    continue
                method = msg.get("method")
                req_id = msg.get("id")
                if method is None:
                    continue
                if req_id is None:
                    self._notification(method, msg.get("params") or {})
                    continue
                if method == "initialize":
                    self.reply(req_id, self._initialize(msg.get("params") or {}))
                elif method == "ping":
                    self.reply(req_id, {})
                elif method == "tools/list":
                    self.reply(req_id, {"tools": TOOLS})
                elif method == "tools/call":
                    self.executor.submit(self._call_tool, req_id, msg.get("params") or {})
                else:
                    self.error(req_id, -32601, f"metodo desconhecido: {method}")
        finally:
            self.executor.shutdown(wait=False, cancel_futures=True)
            try:
                self.manager.close_all()
            except Exception:
                pass
            self.log("bridge encerrada")

    def _notification(self, method: str, params: dict):
        if method in ("notifications/initialized", "notifications/cancelled"):
            return
        self.log(f"notificacao ignorada: {method}")

    def _initialize(self, params: dict) -> dict:
        requested = params.get("protocolVersion")
        protocol = requested if requested in PROTOCOLS else "2024-11-05"
        return {
            "protocolVersion": protocol,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        }

    # ------------------------------------------------------------------ ferramentas
    def _call_tool(self, req_id, params: dict):
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            self.reply(req_id, self._tool_error("argumentos devem ser um objeto"))
            return
        try:
            if name == "consult_planner":
                result = self.manager.consult_planner(
                    task=str(args.get("task") or ""),
                    consultant=str(args.get("consultant") or "auto"),
                    context_files=args.get("context_files") or None,
                    cwd=args.get("cwd") or None,
                )
            elif name == "adversarial_review":
                result = self.manager.adversarial_review(
                    target=str(args.get("target") or "diff"),
                    focus=str(args.get("focus") or ""),
                    cwd=args.get("cwd") or None,
                    consultant=str(args.get("consultant") or "auto"),
                )
            elif name == "consult_followup":
                result = self.manager.followup(str(args.get("consult_id") or ""),
                                               str(args.get("message") or ""))
            elif name == "consult_close":
                result = self.manager.close(str(args.get("consult_id") or ""))
            elif name == "consultants_status":
                result = self.manager.status()
            else:
                self.reply(req_id, self._tool_error(f"ferramenta desconhecida: {name}"))
                return
            self.reply(req_id, self._tool_result(result))
        except ConsultBlocked as e:
            self.reply(req_id, self._tool_error(str(e), e.code, e.consult_id))
        except ConsultNotReady as e:
            self.reply(req_id, self._tool_error(str(e), e.code, e.consult_id))
        except ConsultDisabled as e:
            self.reply(req_id, self._tool_error(str(e), e.code, e.consult_id))
        except ConsultBusy as e:
            self.reply(req_id, self._tool_error(str(e), e.code, e.consult_id))
        except ConsultTimeoutError as e:
            self.reply(req_id, self._tool_error(str(e), e.code, e.consult_id))
        except ConsultError as e:
            self.reply(req_id, self._tool_error(str(e), e.code, e.consult_id))
        except Exception as e:
            self.log("erro na ferramenta:\n" + traceback.format_exc())
            self.reply(req_id, self._tool_error(f"erro interno: {e!r}", "internal"))

    def _tool_result(self, result: dict) -> dict:
        text = self._format(result)
        return {"content": [{"type": "text", "text": text}], "isError": False}

    def _tool_error(self, message: str, code: str = "error",
                    consult_id: str | None = None) -> dict:
        extra = f"\nconsult_id: {consult_id}" if consult_id else ""
        return {"content": [{"type": "text", "text": f"[{code}] {message}{extra}"}],
                "isError": True}

    def _format(self, r: dict) -> str:
        if r.get("ok") and "consultants" in r:
            return json.dumps(r, ensure_ascii=False, indent=2)
        lines = [
            f"consult_id: {r.get('consult_id')}",
            f"consultant: {r.get('consultant')} ({r.get('harness')})",
            f"model: {r.get('model')}",
            f"status: {r.get('status')}",
        ]
        if r.get("duration_s") is not None:
            lines.append(f"duration_s: {r.get('duration_s')}")
        if r.get("prompt_tokens") is not None or r.get("completion_tokens") is not None:
            lines.append(f"tokens: prompt={r.get('prompt_tokens')} "
                         f"completion={r.get('completion_tokens')} "
                         f"cache_read={r.get('cache_read_tokens')}")
        if r.get("answer_path"):
            lines.append(f"answer_path: {r.get('answer_path')}")
        if r.get("transcript_path"):
            lines.append(f"transcript_path: {r.get('transcript_path')}")
        text = r.get("text") or ""
        lines += ["", text]
        out = "\n".join(lines)
        limit = int(self.cfg["consultants"].get("max_answer_bytes", 60_000))
        if len(out) > limit:
            out = out[:limit] + f"\n\n[resposta truncada em {limit} bytes; completa em {r.get('answer_path')}]"
        return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--state-dir")
    a = ap.parse_args()
    try:
        bridge = Bridge(a.config, a.state_dir)
    except Exception as e:
        print(f"orq-bridge: falha ao iniciar: {e!r}", file=sys.stderr)
        return 2
    try:
        bridge.run()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
