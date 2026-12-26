#!/usr/bin/env python3
"""Backend falso que reproduz o vazamento de tool call do Qwen coder (sem GPU).

O corpo do pedido traz `x_seq` (lista de cenarios) e `x_id`; a N-esima chamada com o mesmo `x_id` usa
x_seq[min(N, len-1)]. Cada corpo recebido vai (uma linha JSON) em `<log>.bodies`.

Cenarios do Miro: miro_unknown (tool inexistente), miro_wrong_closer (tool real, fechamento trocado), miro_good,
miro_final. Cenarios: leak (nome inexistente `ash`), leak_valid (XML de `shell`, resgatavel), prose_leak (prosa + XML
em pedacinhos de 5 caracteres, cortando o marcador no meio), good (tool_calls de verdade), text (texto lento),
text_with_lt (texto com `<` que nao e marcador).
"""
import argparse
import json
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, required=True)
ap.add_argument("--name", default="x")
ap.add_argument("--log", required=True)
ap.add_argument("--boot-delay", type=float, default=0.0)
a, _ = ap.parse_known_args()

LEAK = ("<tool_call>\n<function=ash>\n<parameter=command>\npip3 show panda3d 2  1dev 2>&1 | head -40\n"
        "</parameter>\n</function>\n</tool_call>")
LEAK_VALID = ("<tool_call>\n<function=shell>\n<parameter=command>\nls -la\n</parameter>\n"
              "<parameter=timeout>30</parameter>\n</function>\n</tool_call>")
# MiroThinker (researcher): texto real da sessao do opencode de 22/11 (tool `models` nao existe) e variantes.
MIRO_UNKNOWN = ('<use_mcp_tool>\n<server_name>opencode</server_name>\n<tool_name>models</tool_name>\n<arguments>\n'
                '{"query": "reinforcement learning"}\n</tool_call>')
MIRO_WRONG_CLOSER = MIRO_UNKNOWN.replace("models", "websearch")
MIRO_GOOD = '<tool_call>{"name": "websearch", "arguments": {"query": "game-based reinforcement learning"}}</tool_call>'
# GLM-5.3 no Maya (coder-glm, 27/11): textos reais que o parser do Maya devolveu como content.
GLM_ARGS = ('<tool_call>shell</arg_value><arg_key>command</arg_key><arg_value>pwd && ls && echo "---" && '
            'ls runs/ 2>/dev/null | head -20</arg_value></tool_call>')
GLM_CALL = ('<tool_call>shell({"command":"RB_DATA=\\"${RB_DATA:-data/items.jsonl}\\" python -m rb.session next '
            '--run \\"${RB_RUN:-runs/opencode-session.jsonl}\\""})')
GLM_UNKNOWN = "<tool_call>ash<arg_key>command</arg_key><arg_value>pip3 show panda3d</arg_value></tool_call>"
GLM_PROSE = ("O template do GLM envolve cada chamada em `<tool_call>` e fecha com `</tool_call>`; "
             "os argumentos vao em pares de chave e valor, um por parametro, sem JSON.")


def pieces(text: str, n: int) -> list[str]:
    return [text[i:i + n] for i in range(0, len(text), n)]


SCEN = {
    "glm_args": {"reasoning": ["Listando runs.\n"], "content": pieces(GLM_ARGS, 9)},
    "glm_call": {"reasoning": ["Proximo item.\n"], "content": ["Vou continuar.\n"] + pieces(GLM_CALL, 4)},
    "glm_unknown": {"reasoning": ["Checando.\n"], "content": [GLM_UNKNOWN]},
    "glm_prose": {"reasoning": [], "content": pieces(GLM_PROSE, 6), "delay": 0.05},
    "miro_unknown": {"reasoning": [], "content": [MIRO_UNKNOWN]},
    "miro_wrong_closer": {"reasoning": [], "content": [MIRO_WRONG_CLOSER]},
    "miro_good": {"reasoning": [], "content": [MIRO_GOOD]},
    "miro_final": {"reasoning": [], "content": ["Resumo final: jogos em RL melhoram o raciocinio."]},
    "leak": {"reasoning": ["Vou olhar o ambiente. ", "Varias checagens.\n"], "content": [LEAK]},
    "leak_valid": {"reasoning": ["Listando.\n"], "content": [LEAK_VALID]},
    "prose_leak": {"reasoning": [], "content": ["Vou rodar um comando.\n"] +
                   [LEAK_VALID[i:i + 5] for i in range(0, len(LEAK_VALID), 5)]},
    "good": {"reasoning": ["Agora com a ferramenta certa. ", "Usando shell.\n"],
             "tool_calls": [{"name": "shell", "args": {"command": "pip3 show panda3d"}}]},
    "text": {"reasoning": [], "content": ["Esta ", "e uma ", "resposta ", "final ", "longa."], "delay": 0.3},
    "text_with_lt": {"reasoning": [], "content": ["se a", "<b entao ", "x <y> ok ", "<tool", " nao e tag"]},
}
counts: dict = {}
lock = threading.Lock()
ready = threading.Event()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not ready.is_set():
            return self._json(503, {"error": "loading"})
        self._json(200, {"object": "list", "data": [{"id": a.name}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        xid, seq = body.get("x_id", "?"), body.get("x_seq") or ["good"]
        with lock:
            n = counts.get(xid, 0)
            counts[xid] = n + 1
        sc = SCEN[seq[min(n, len(seq) - 1)]]
        msgs = body.get("messages") or []
        with open(a.log + ".bodies", "a") as f:
            f.write(json.dumps({"x_id": xid, "attempt": n, "n_msgs": len(msgs), "has_tools": bool(body.get("tools")),
                                "last": [{"role": m.get("role"), "content": m.get("content")} for m in msgs[-2:]]}) + "\n")
        calls = [{"id": f"call_{i}", "type": "function",
                  "function": {"name": t["name"], "arguments": json.dumps(t["args"])}}
                 for i, t in enumerate(sc.get("tool_calls") or [])]
        delay = sc.get("delay", 0.2)
        if not body.get("stream"):
            time.sleep(delay)
            msg = {"role": "assistant", "content": "".join(sc.get("content") or []) or None,
                   "reasoning_content": "".join(sc["reasoning"])}
            if calls:
                msg["tool_calls"] = calls
            return self._json(200, {"id": "x", "object": "chat.completion", "created": 1, "model": a.name,
                                    "choices": [{"index": 0, "message": msg,
                                                 "finish_reason": "tool_calls" if calls else "stop"}],
                                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def ev(obj):
            data = b"data: " + (json.dumps(obj).encode() if obj != "[DONE]" else b"[DONE]") + b"\n\n"
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            self.wfile.flush()

        base = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": a.name}

        def delta(d, fin=None):
            ev({**base, "choices": [{"index": 0, "delta": d, "finish_reason": fin}]})

        delta({"role": "assistant", "content": ""})
        for piece in sc["reasoning"]:
            time.sleep(delay)
            delta({"reasoning_content": piece})
        for piece in sc.get("content") or []:
            time.sleep(delay if sc.get("delay") else 0.01)
            delta({"content": piece})
        for i, c in enumerate(calls):
            delta({"tool_calls": [{**c, "index": i}]})
        delta({}, "tool_calls" if calls else "stop")
        ev({**base, "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
        ev("[DONE]")
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


def on_term(*_):
    with open(a.log, "a") as f:
        f.write(f"STOP {a.name} {os.getpid()} {time.time():.3f}\n")
    os._exit(0)


signal.signal(signal.SIGTERM, on_term)
srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
time.sleep(a.boot_delay)
ready.set()
while True:
    time.sleep(1)
