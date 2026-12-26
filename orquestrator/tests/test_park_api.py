"""POST /api/park/{drop,disk,free}: os botoes do painel do park (IK2_PARK).

A API e montada sozinha (sem o agendador): um `sched` de mentira com o modelo no ar e um worker HTTP de mentira que
responde `/park` e `/park/<op>` como o serve/server.py do maya. Cobre a validacao, a origem, o repasse ao worker
(corpo, codigo e rotulo) e a atualizacao do `park_live`; o motor de verdade fica nos testes ao vivo.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from orq.api import register_api

MODEL = "Inkling-2-Mini (UD-Q4_K_XL)"


class Worker:
    """serve/server.py do maya, so as rotas do park."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.reply = (200, {"ok": True, "op": "drop", "slot": 2, "text": "dropped"})
        self.slots_after = [{"i": 0, "used": 0}]
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/park":
                    self._send(200, {"ts": 1.0, "engine": {"n": 4, "slots": outer.slots_after}, "sessions": []})
                else:
                    self._send(404, {})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                outer.calls.append((self.path, body))
                self._send(*outer.reply)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def api(tmp_path):
    w = Worker()
    app = FastAPI()
    app.state.sched = SimpleNamespace(models={MODEL: {"port": w.port}},
                                      park_live={"model": MODEL, "ts": 0.0, "data": {"engine": {"slots": []}}})
    app.state.store = None
    register_api(app, {"state_dir": str(tmp_path)})
    yield TestClient(app, base_url="http://127.0.0.1"), w, app
    w.close()


def test_drop_forwards_the_slot_and_refreshes_the_live_park(api):
    c, w, app = api
    r = c.post("/api/park/drop", json={"slot": 2})
    assert r.status_code == 200
    b = r.json()
    assert b["ok"] is True and b["slot"] == 2 and b["label"] == "excluir o cache" and b["model"] == MODEL
    assert w.calls == [("/park/drop", {"slot": 2})]
    live = app.state.sched.park_live
    assert live["ts"] > 0 and live["data"]["engine"]["slots"] == w.slots_after   # o painel ve a vaga mudar na hora


def test_disk_and_free_labels(api):
    c, w, _ = api
    w.reply = (200, {"ok": True, "op": "disk", "slot": 1, "text": "on the disk"})
    assert c.post("/api/park/disk", json={"slot": 1}).json()["label"] == "standby em disco"
    w.reply = (200, {"ok": True, "op": "free", "slot": 3, "text": "slot freed"})
    r = c.post("/api/park/free")                       # `free` nao leva vaga
    assert r.status_code == 200 and r.json()["label"] == "liberar uma vaga"
    assert w.calls[-1] == ("/park/free", {})


def test_the_engines_refusal_passes_through_and_the_live_park_is_kept(api):
    c, w, app = api
    w.reply = (409, {"ok": False, "op": "free", "slot": -1, "text": "no slot to free but the model's own"})
    before = app.state.sched.park_live
    r = c.post("/api/park/free")
    assert r.status_code == 409 and r.json()["ok"] is False and "model's own" in r.json()["text"]
    assert app.state.sched.park_live is before


def test_validation(api):
    c, w, _ = api
    assert c.post("/api/park/nope", json={"slot": 1}).status_code == 404
    assert c.post("/api/park/drop", json={}).status_code == 400                 # falta a vaga
    assert c.post("/api/park/disk", json={"slot": "1"}).status_code == 400      # a vaga e um inteiro
    assert w.calls == []                                                        # nada chegou ao motor


def test_only_local_origins(api):
    c, w, _ = api
    r = c.post("/api/park/drop", json={"slot": 1}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403 and w.calls == []


def test_no_model_with_park_and_dead_worker(api):
    c, w, app = api
    app.state.sched.park_live = None
    assert c.post("/api/park/drop", json={"slot": 1}).status_code == 409
    app.state.sched.park_live = {"model": MODEL, "ts": 0.0, "data": {}}
    w.close()
    assert c.post("/api/park/drop", json={"slot": 1}).status_code == 502
