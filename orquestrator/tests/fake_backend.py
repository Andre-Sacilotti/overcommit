#!/usr/bin/env python3
"""Backend falso para testar o agendador sem GPU.

Registra START/STOP (com timestamp) em --log para provar que dois backends nunca coexistem.
`--boot-delay` simula a carga do modelo (o START e escrito antes: a VRAM e tomada ao comecar a carregar).
O corpo do pedido pode trazer `x_work_s` (quanto tempo gerar) e `x_fail` (devolve HTTP 400).
"""
import argparse
import json
import os
import re
import signal
import struct
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, required=True)
ap.add_argument("--name", required=True)
ap.add_argument("--log", required=True)
ap.add_argument("--boot-delay", type=float, default=0.0)
ap.add_argument("--stop-delay", type=float, default=0.0)
ap.add_argument("--child", action="store_true", help="sobe um filho (simula o strata-host)")
# Modo "llama-server de 1 slot" (so com --slot-save-path): /apply-template, /tokenize, /slots/0?action=...
# e um chat que mede o prefixo reaproveitado do slot (ver tests/test_kvcache.py).
ap.add_argument("--slot-save-path", default="")
ap.add_argument("--slot-log", default="", help="JSONL com um registro por chat/save/restore")
ap.add_argument("--prefill-s-per-token", type=float, default=0.0)
ap.add_argument("--bytes-per-token", type=int, default=2000)
# ignora flags extras (ex.: -ts/-ctk/-ctv/-c usados no teste da API de parametros)
a, _ = ap.parse_known_args()


def note(kind: str):
    with open(a.log, "a") as f:
        f.write(f"{kind} {a.name} {os.getpid()} {time.time():.3f}\n")
        f.flush()


ready = threading.Event()
SLOT = {"tokens": []}      # conteudo do unico slot
SLOT_LOCK = threading.Lock()


def slot_log(**kw):
    if a.slot_log:
        with open(a.slot_log, "a") as f:
            f.write(json.dumps({"t": round(time.time(), 3), **kw}) + "\n")


def _text(content):
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content or ""


def apply_template(body):
    out = "".join(f"<{m.get('role')}> {_text(m.get('content'))}\n" for m in body.get("messages") or [])
    return out + "<assistant> <think>"    # o generation prompt tem um token que o historico nao re-renderiza


def tokenize(text, add_special=True):
    toks = [(zlib.crc32(w.encode()) % 50000) + 10 for w in re.findall(r"\S+|\n", text)]
    return ([1] if add_special else []) + toks


def lcp(x, y):
    n = 0
    for p, q in zip(x, y):
        if p != q:
            break
        n += 1
    return n


def write_slot_file(path, tokens):
    packed = [0xFFFFFFFF, 1, len(tokens), *tokens, 0]
    with open(path, "wb") as f:
        f.write(struct.pack("<III", 0x67677371, 4, len(packed)))
        f.write(struct.pack(f"<{len(packed)}I", *packed))
        f.write(b"\0" * (len(tokens) * a.bytes_per_token))
    return os.path.getsize(path)


def read_slot_file(path):
    with open(path, "rb") as f:
        magic, ver, n = struct.unpack("<III", f.read(12))
        assert magic == 0x67677371 and ver == 4
        packed = struct.unpack(f"<{n}I", f.read(4 * n))
    return list(packed[3:3 + packed[2]])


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

    def _slot_api(self, body):
        u = urlparse(self.path)
        j = lambda code, obj: (self._json(code, obj), True)[1]  # noqa: E731
        if u.path == "/apply-template":
            return j(200, {"prompt": apply_template(body)})
        if u.path == "/tokenize":
            return j(200, {"tokens": tokenize(body.get("content", ""), bool(body.get("add_special")))})
        if u.path.startswith("/slots/"):
            action = parse_qs(u.query).get("action", [""])[0]
            fn = body.get("filename", "")
            if not a.slot_save_path or "/" in fn:
                return j(400, {"error": "slot save disabled or invalid filename"})
            path = os.path.join(a.slot_save_path, fn)
            with SLOT_LOCK:
                t0 = time.time()
                if action == "save":
                    n = write_slot_file(path, SLOT["tokens"])
                    slot_log(ev="save", file=fn, n_tokens=len(SLOT["tokens"]))
                    return j(200, {"id_slot": 0, "filename": fn, "n_saved": len(SLOT["tokens"]),
                                            "n_written": n, "timings": {"save_ms": (time.time() - t0) * 1000}})
                if action == "restore":
                    if not os.path.exists(path):
                        return j(400, {"error": "no such file"})
                    SLOT["tokens"] = read_slot_file(path)
                    slot_log(ev="restore", file=fn, n_tokens=len(SLOT["tokens"]))
                    return j(200, {"id_slot": 0, "filename": fn, "n_restored": len(SLOT["tokens"]),
                                            "n_read": os.path.getsize(path),
                                            "timings": {"restore_ms": (time.time() - t0) * 1000}})
            return j(400, {"error": "bad action"})
        return False

    def _slot_chat(self, body):
        """Chat que reaproveita o prefixo do slot e grava prompt + resposta nele (como o llama-server)."""
        prompt = tokenize(apply_template(body), True)
        with SLOT_LOCK:
            cached = lcp(prompt, SLOT["tokens"])
            processed = len(prompt) - cached
            slot_log(ev="chat", n_prompt=len(prompt), n_cached=cached, n_processed=processed)
        time.sleep(processed * a.prefill_s_per_token)
        with SLOT_LOCK:
            SLOT["tokens"] = prompt + [100000 + i for i in range(int(body.get("x_gen", 8)))]
        return self._json(200, {"choices": [{"message": {"role": "assistant", "content": a.name}}],
                                "timings": {"prompt_n": processed, "cache_n": cached}})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == "/conversations/end" and a.name == "srv-coder":   # (so este conhece a rota)
            return self._json(200, {"ended": body.get("session") == "ses_sub"})
        if a.slot_save_path or a.slot_log:
            if self._slot_api(body):
                return
            if body.get("model") == a.name and not body.get("stream") and "x_work_s" not in body \
                    and "x_fail" not in body:
                return self._slot_chat(body)
        if body.get("model") != a.name:
            return self._json(404, {"error": f"model {body.get('model')!r} != {a.name!r}"})
        if body.get("x_fail"):
            return self._json(400, {"error": "x_fail"})
        work = float(body.get("x_work_s", 0.05))
        if not body.get("stream"):
            time.sleep(work)
            return self._json(200, {"choices": [{"message": {"role": "assistant", "content": a.name}}]})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def chunk(b: bytes):
            self.wfile.write(f"{len(b):x}\r\n".encode() + b + b"\r\n")
            self.wfile.flush()

        t_end = time.time() + work
        n = 0
        while True:
            chunk(f'data: {json.dumps({"choices": [{"delta": {"content": a.name + str(n)}}]})}\n\n'.encode())
            n += 1
            if time.time() >= t_end:
                break
            time.sleep(min(0.1, max(0.0, t_end - time.time())))
        chunk(b"data: [DONE]\n\n")
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


def on_term(*_):
    if a.stop_delay:
        time.sleep(a.stop_delay)
    note("STOP")
    os._exit(0)


signal.signal(signal.SIGTERM, on_term)
note("START")
if a.child:
    import subprocess
    subprocess.Popen(["sleep", "600"])
srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
time.sleep(a.boot_delay)
ready.set()
while True:
    time.sleep(1)
