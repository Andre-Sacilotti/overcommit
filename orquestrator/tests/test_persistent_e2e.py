
"""E2E do persistent-reasoning com opencode2 real, provider falso e espelho falso (sem GPU).

Roda so com PERSISTENT_E2E=1: sobe um `opencode2 serve` isolado (XDG/HOME temporarios, porta propria),
nao toca o servico nem as sessoes do usuario. Rodar:
    PERSISTENT_E2E=1 python3 -m pytest -q tests/test_persistent_e2e.py
"""
from __future__ import annotations

import base64, json, os, re, shutil, signal, socket, subprocess, sys, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = "/tmp"
PLUGIN = str(Path(__file__).resolve().parent.parent / "opencode" / "plugins" / "persistent-reasoning")


def _opencode_bin():
    cand = os.environ.get("OPENCODE_BIN") or shutil.which("opencode2") or os.path.expanduser("~/.opencode/bin/opencode2")
    return cand if cand and Path(cand).exists() else None


OPENCODE = _opencode_bin() or ""

pytestmark = pytest.mark.skipif(
    os.environ.get("PERSISTENT_E2E") != "1" or not OPENCODE,
    reason="defina PERSISTENT_E2E=1 e tenha opencode2 (ou OPENCODE_BIN) para rodar o E2E",
)

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

def flatten(content):
    if isinstance(content, str): return content
    if isinstance(content, list):
        out = []
        for p in content:
            if isinstance(p, dict):
                if p.get("type") == "text": out.append(str(p.get("text", "")))
                elif "text" in p: out.append(str(p.get("text", "")))
        return "\n".join(out)
    return str(content or "")

class Recorder:
    def __init__(self):
        self.records = []
        self.lock = threading.Lock()
    def add(self, rec):
        with self.lock:
            rec["seq"] = len(self.records) + 1
            self.records.append(rec)
    def for_sid(self, sid):
        with self.lock:
            return [r for r in self.records if r.get("sid") == sid]

class FakeProvider:
    def __init__(self):
        self.rec = Recorder()
        outer = self
        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
            def _json(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
            def do_GET(self):
                if self.path.endswith("/models"):
                    self._json(200, {"object": "list", "data": [{"id": "fake-model", "object": "model", "created": 0, "owned_by": "fake"}]})
                else: self._json(404, {})
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                try: body = json.loads(raw)
                except Exception: body = {}
                sid = self.headers.get("x-opencode-session-id")
                outer.rec.add({"sid": sid, "path": self.path, "body": body, "ts": time.time()})
                messages = body.get("messages") or []
                system = "\n".join(flatten(m.get("content")) for m in messages if m.get("role") == "system")
                real_msgs = [m for m in messages if not (m.get("role") == "user" and flatten(m.get("content")).startswith("<persistent-runtime>"))]
                last = real_msgs[-1] if real_msgs else (messages[-1] if messages else {})
                last_text = flatten(last.get("content"))
                tail_text = flatten(messages[-1].get("content")) if messages else ""
                tool_names = [((t.get("function") or {}).get("name")) for t in (body.get("tools") or [])]
                user_texts = "\n".join(flatten(m.get("content")) for m in messages if m.get("role") == "user")
                tool_call = None; text = "OK final answer."
                if "prazo curto" in system:
                    time.sleep(0.25)
                    if "deadline_reached: true" in tail_text:
                        text = "relatorio final do prazo"
                    elif "persistent_clock" in tool_names:
                        tool_call = {"id": "call_clock", "type": "function", "function": {"name": "persistent_clock", "arguments": "{}"}}
                    else:
                        text = "ainda tentando o objetivo"
                elif "objetivo de teste" in system:
                    if last.get("role") == "tool":
                        if "Objective recorded as achieved" in last_text:
                            text = "resposta final obrigado"
                        else:
                            text = "resultado parcial apos ferramenta"
                    elif "Automatic continuation" in user_texts:
                        if "persistent_done" in tool_names:
                            tool_call = {"id": "call_done", "type": "function", "function": {"name": "persistent_done", "arguments": json.dumps({"summary": "feito", "evidence": "verificado"})}}
                        else:
                            text = "ERRO sem persistent_done"
                    elif "persistent_note" in tool_names:
                        tool_call = {"id": "call_note", "type": "function", "function": {"name": "persistent_note", "arguments": json.dumps({"text": "anotei algo"})}}
                    else:
                        text = "ERRO sem persistent_note"
                model = body.get("model", "fake-model"); created = int(time.time())
                if body.get("stream"):
                    self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Cache-Control", "no-cache"); self.send_header("Connection", "close"); self.end_headers()
                    def send(chunk): self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode()); self.wfile.flush()
                    base = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": created, "model": model}
                    if tool_call:
                        send({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": None, "tool_calls": [{"index": 0, **tool_call}]}, "finish_reason": None}]})
                        send({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
                    else:
                        send({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]})
                        send({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
                    self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush(); self.close_connection = True
                else:
                    msg = {"role": "assistant", "content": None, "tool_calls": [tool_call]} if tool_call else {"role": "assistant", "content": text}
                    self._json(200, {"id": "chatcmpl-1", "object": "chat.completion", "created": created, "model": model, "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if tool_call else "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
        self.port = free_port()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
    def close(self):
        self.httpd.shutdown(); self.httpd.server_close()

class Mirror:
    def __init__(self):
        self.posts = []; self.lock = threading.Lock()
        outer = self
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                try: body = json.loads(self.rfile.read(n))
                except Exception: body = None
                with outer.lock: outer.posts.append(body)
                data = b'{"ok":true}'
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
        self.port = free_port()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
    def close(self):
        self.httpd.shutdown(); self.httpd.server_close()

class Server:
    def __init__(self, base, plugins, provider_port, env_extra=None):
        self.base = base
        self.xdg = os.path.join(base, "xdg")
        shutil.rmtree(self.xdg, ignore_errors=True)
        os.makedirs(os.path.join(self.xdg, "config", "opencode"), exist_ok=True)
        self.project = os.path.join(ROOT, "project-shared")
        os.makedirs(self.project, exist_ok=True)
        cfg = {
            "$schema": "https://opencode.ai/config.json",
            "autoupdate": False, "share": "disabled",
            "provider": {"fake": {"npm": "@ai-sdk/openai-compatible", "name": "Fake",
                "options": {"baseURL": f"http://127.0.0.1:{provider_port}/v1", "apiKey": "dummy", "timeout": False},
                "models": {"fake-model": {"id": "fake-model", "name": "Fake Model", "tool_call": True, "reasoning": False,
                    "limit": {"context": 32000, "input": 28000, "output": 4000}}}}},
            "model": "fake/fake-model", "small_model": "fake/fake-model",
        }
        if plugins: cfg["plugins"] = plugins
        with open(os.path.join(self.xdg, "config", "opencode", "opencode.json"), "w") as f: json.dump(cfg, f)
        self.port = free_port()
        self.log = os.path.join(base, "server.log")
        env = dict(os.environ)
        env.update({"XDG_CONFIG_HOME": os.path.join(self.xdg, "config"), "XDG_DATA_HOME": os.path.join(self.xdg, "data"),
                    "XDG_STATE_HOME": os.path.join(self.xdg, "state"), "XDG_CACHE_HOME": os.path.join(self.xdg, "cache"),
                    "HOME": self.xdg})
        if env_extra: env.update(env_extra)
        self.proc = subprocess.Popen([OPENCODE, "serve", "--hostname", "127.0.0.1", "--port", str(self.port), "--print-logs"],
                                     cwd=self.project, env=env,
                                     stdout=open(self.log, "w"), stderr=subprocess.STDOUT, start_new_session=True)
        self.password = None
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                txt = open(self.log).read()
                m = re.search(r"server password (\S+)", txt)
                if m: self.password = m.group(1); break
            except FileNotFoundError: pass
            time.sleep(0.1)
        if not self.password: raise RuntimeError("no password: " + open(self.log).read()[-2000:])
        time.sleep(0.3)
        for _ in range(50):
            try:
                self.api("GET", "/api/info"); return
            except Exception: time.sleep(0.1)
        raise RuntimeError("server did not answer")
    def api(self, method, path, data=None, timeout=20):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method)
        req.add_header("Authorization", "Basic " + base64.b64encode(f"opencode:{self.password}".encode()).decode())
        body = None
        if data is not None:
            body = json.dumps(data).encode(); req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, data=body, timeout=timeout) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
    def create_session(self, title="t"):
        code, out = self.api("POST", "/api/session", {"title": title})
        assert code == 200, (code, out)
        return out["data"]["id"]
    def close(self):
        try: os.killpg(self.proc.pid, signal.SIGTERM)
        except Exception: pass
        try: self.proc.wait(timeout=5)
        except Exception:
            try: os.killpg(self.proc.pid, signal.SIGKILL)
            except Exception: pass

def body_flat(body):
    msgs = body.get("messages") or []
    return {
        "model": body.get("model"),
        "tools": [(t.get("function") or {}).get("name") for t in (body.get("tools") or [])],
        "messages": [{"role": m.get("role"), "content": flatten(m.get("content"))} for m in msgs],
        "system": "\n".join(flatten(m.get("content")) for m in msgs if m.get("role") == "system"),
    }

def wait_for(fn, timeout=15, what="cond"):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v: return v
        time.sleep(0.1)
    raise AssertionError("timeout waiting for " + what)

def read_state(state_dir):
    try:
        return json.load(open(os.path.join(state_dir, "state.json")))
    except Exception:
        return {"runs": {}}

def test_persistent_e2e(tmp_path):
    global ROOT
    ROOT = str(tmp_path)
    os.makedirs(ROOT, exist_ok=True)
    provider = FakeProvider()
    try:
        # ---- 1) baseline sem plugin vs com plugin: sessao intocada deve ter o MESMO request
        s0 = Server(os.path.join(ROOT, "run0"), [], provider.port)
        try:
            sid0 = s0.create_session("plain")
            code, _ = s0.api("POST", f"/api/session/{sid0}/prompt", {"text": "plain hello", "delivery": "queue"})
            assert code == 200, code
            wait_for(lambda: provider.rec.for_sid(sid0), 10, "baseline request")
            base = body_flat(provider.rec.for_sid(sid0)[0]["body"])
        finally:
            s0.close()
        shutil.rmtree(os.path.join(ROOT, "run1"), ignore_errors=True)
        state_dir = os.path.join(ROOT, "run1", "pstate")
        mirror = Mirror()
        envp = {"PERSISTENT_STATE_DIR": state_dir, "PERSISTENT_LOG": os.path.join(ROOT, "run1", "plugin.log"),
                "PERSISTENT_ORQ_URL": f"http://127.0.0.1:{mirror.port}", "PERSISTENT_RETRY_MS": "300",
                "PERSISTENT_RESUME_MS": "100000", "PERSISTENT_SAVE_MS": "20", "PERSISTENT_MIRROR_MS": "20"}
        s1 = Server(os.path.join(ROOT, "run1"), [PLUGIN], provider.port, envp)
        try:
            sid_plain = s1.create_session("plain plugin")
            code, _ = s1.api("POST", f"/api/session/{sid_plain}/prompt", {"text": "plain hello", "delivery": "queue"})
            assert code == 200, code
            wait_for(lambda: provider.rec.for_sid(sid_plain), 10, "plugin plain request")
            with_plugin = body_flat(provider.rec.for_sid(sid_plain)[0]["body"])
            assert with_plugin["tools"] == base["tools"], (with_plugin["tools"], base["tools"])
            assert with_plugin["system"] == base["system"], "system mudou para sessao intocada"
            assert with_plugin["messages"] == base["messages"], "messages mudaram para sessao intocada"
            assert not any("persistent" in t for t in with_plugin["tools"])
            assert "<context key=\"persistent-reasoning\">" not in with_plugin["system"]
            assert "<persistent-runtime>" not in json.dumps(with_plugin["messages"])
            print("PASS 1: sessao intocada recebe request identico (tools/system/messages) e sem ferramentas proprias")

            # ---- 2) fluxo completo: /persistent -> note -> parcial -> synthetic -> done -> final
            sid = s1.create_session("persistente")
            code, out = s1.api("POST", f"/api/session/{sid}/command", {"name": "persistent", "text": "5m objetivo de teste"})
            assert code == 204, (code, out)
            wait_for(lambda: read_state(state_dir)["runs"].get(sid, {}).get("state") == "done", 20, "state done")
            wait_for(lambda: any(r.get("kind") == "final" for r in read_state(state_dir)["runs"][sid].get("results", [])), 10, "final result")
            reqs = provider.rec.for_sid(sid)
            assert len(reqs) == 4, f"esperava 4 requests, veio {len(reqs)}: {[body_flat(r['body'])['messages'][-1] for r in reqs]}"
            flats = [body_flat(r["body"]) for r in reqs]
            for i, f in enumerate(flats):
                assert "persistent_clock" in f["tools"] and "persistent_done" in f["tools"] and "persistent_note" in f["tools"], (i, f["tools"])
                assert "<context key=\"persistent-reasoning\">" in f["system"], i
                assert "objetivo de teste" in f["system"], i
                assert f["messages"][-1]["content"].startswith("<persistent-runtime>"), (i, f["messages"][-1])
                assert "now_utc:" in f["messages"][-1]["content"] and "deadline_utc:" in f["messages"][-1]["content"]
            static0 = flats[0]["system"]
            assert all(f["system"] == static0 for f in flats), "bloco estatico do system mudou entre passos"
            # request 2: resultado do persistent_note executado pelo opencode
            last2 = flats[1]["messages"][-1]
            assert "Note saved in the persistent journal" in json.dumps(flats[1]["messages"]), flats[1]["messages"][-3:]
            # request 3: continuacao automatica sintetica presente no historico e lembrete novo na cauda
            joined3 = "\n".join(m["content"] for m in flats[2]["messages"] if m["role"] == "user")
            assert "Automatic continuation" in joined3, joined3[-500:]
            # request 4: estado done no lembrete e resultado da tool done
            assert "run_state: done" in flats[3]["messages"][-1]["content"], flats[3]["messages"][-1]["content"]
            assert "Objective recorded as achieved" in json.dumps(flats[3]["messages"])
            st = read_state(state_dir)["runs"][sid]
            assert st["attempts"] == 1 and st["steps"] == 4, (st["attempts"], st["steps"])
            assert st["results"][0]["kind"] == "attempt" and "resultado parcial" in st["results"][0]["text"]
            assert any(r["kind"] == "done" and r["text"] == "feito" and r["evidence"] == "verificado" for r in st["results"])
            assert any(r["kind"] == "final" and r["text"] == "resposta final obrigado" for r in st["results"])
            def latest_mirror(run_id):
                with mirror.lock:
                    ps = [p for p in mirror.posts if p and p.get("run_id") == run_id]
                return ps[-1] if ps else None
            wait_for(lambda: (latest_mirror(st["run_id"]) or {}).get("state") == "done" and any(r.get("kind") == "final" for r in (latest_mirror(st["run_id"]) or {}).get("results", [])), 10, "mirror done/final")
            mp = latest_mirror(st["run_id"])
            assert mp["session_hash"] and mp["session_hash"] != sid and sid not in json.dumps(mp), "vazou id da sessao no espelho"
            assert mp["objective"] == "objetivo de teste" and mp["notes"][0]["text"] == "anotei algo"
            assert mp["steps"] == 4 and mp["attempts"] == 1
            print("PASS 2: /persistent -> note -> parcial -> continuacao sintetica -> done -> final; system estavel; espelho ok")

            # ---- 3) prazo: vence, wrap-up sem ferramentas, para de continuar
            sid2 = s1.create_session("prazo")
            code, out = s1.api("POST", f"/api/session/{sid2}/command", {"name": "persistent", "text": "2s prazo curto de teste"})
            assert code == 204, (code, out)
            wait_for(lambda: read_state(state_dir)["runs"].get(sid2, {}).get("state") == "incomplete", 15, "state incomplete")
            # deixa terminar qualquer passo que ja estava em voo (wrap-up) e confere que parou
            time.sleep(1.2)
            st2 = read_state(state_dir)["runs"][sid2]
            assert st2["reason"] == "reasoning_deadline_exceeded", st2
            reqs2 = provider.rec.for_sid(sid2)
            flats2 = [body_flat(r["body"]) for r in reqs2]
            deadline_ts = st2["deadline"] / 1000.0
            after = [r for r in reqs2 if r["ts"] > deadline_ts + 0.05]
            wrap = [f for f in flats2 if "deadline_reached: true" in f["messages"][-1]["content"]]
            assert all(f["tools"] == [] for f in wrap), "wrap-up ainda tinha ferramentas"
            # nenhum passo novo de trabalho depois do corte: ou para no corte, ou faz no maximo o wrap-up sem ferramentas
            for r in after:
                f = body_flat(r["body"])
                assert f["tools"] == [], f"request depois do prazo com ferramentas: {f['tools']}"
            n_after = len(provider.rec.for_sid(sid2))
            time.sleep(0.9)
            assert len(provider.rec.for_sid(sid2)) == n_after, "continuou chamando o modelo depois do prazo"
            st2b = read_state(state_dir)["runs"][sid2]
            assert st2b["state"] == "incomplete" and st2b["attempts"] == st2["attempts"], "continuou tentando depois de incomplete"
            assert wrap, "o passo em voo devia ter virado wrap-up sem ferramentas"
            assert st2b["wrapup_sent"] is True
            assert any(r.get("kind") == "final" and "relatorio final do prazo" in r.get("text", "") for r in st2b["results"]), st2b["results"]
            print(f"PASS 3: prazo venceu em {len(reqs2)} requests ({len(after)} depois do corte, wrap-up sem ferramentas); parou; estado incomplete com final")
        finally:
            s1.close(); mirror.close()
    finally:
        provider.close()

