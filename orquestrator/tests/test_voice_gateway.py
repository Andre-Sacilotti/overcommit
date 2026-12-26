"""Tests for tools/voice-lab/voice_gateway.py with fake upstream servers.

No GPU, no model: the fake Voxtral returns a fixed transcript/answer/tool_call
and the fake Kokoro returns a tiny PCM WAV. Exercises health, turn, continue,
transcribe, speech proxy, upload/format limits and voice mapping.
"""
from __future__ import annotations

import importlib.util
import io
import json
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
GATEWAY = ROOT / "tools" / "voice-lab" / "voice_gateway.py"


def make_wav(seconds: float = 1.0, rate: int = 16000, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds) * channels)
    return buf.getvalue()


class _Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    last_body: dict = {}
    wav: bytes = b""

    def log_message(self, *_args):  # silence
        pass

    def _json(self, code: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _wav(self, raw: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class FakeVoxtral(_Upstream):
    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"status": "ok"})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        size = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size) or b"{}")
        type(self).last_body = body
        messages = body.get("messages") or []
        system = ""
        if messages and isinstance(messages[0], dict):
            content = messages[0].get("content")
            system = content if isinstance(content, str) else ""
        if "reconhecimento de fala" in system or "speech recognition" in system:
            message = {"role": "assistant", "content": "Qual é a capital do Brasil?"}
        elif any(isinstance(m, dict) and m.get("role") == "tool" for m in messages):
            message = {"role": "assistant", "content": "A temperatura é 27 graus."}
        elif body.get("tools"):
            message = {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city":"São Paulo"}'},
                }],
            }
        else:
            message = {"role": "assistant", "content": "Brasília."}
        self._json(200, {"choices": [{"message": message}]})


class FakeKokoro(_Upstream):
    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"status": "ok"})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        size = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size) or b"{}")
        type(self).last_body = body
        self._wav(type(self).wav)


@pytest.fixture(scope="module")
def upstreams():
    FakeVoxtral.wav = make_wav(0.2)
    FakeKokoro.wav = make_wav(0.2, rate=24000)
    servers = {}
    for name, handler in (("voxtral", FakeVoxtral), ("kokoro", FakeKokoro)):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        servers[name] = (srv, f"http://127.0.0.1:{srv.server_address[1]}")
    yield {k: v[1] for k, v in servers.items()}
    for srv, _ in servers.values():
        srv.shutdown()
        srv.server_close()


def load_gateway(voxtral: str, kokoro: str):
    spec = importlib.util.spec_from_file_location("voice_gateway_test", GATEWAY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.VOXTRAL_URL = voxtral.rstrip("/")
    mod.KOKORO_URL = kokoro.rstrip("/")
    return mod


@pytest.fixture()
def gw(upstreams):
    mod = load_gateway(upstreams["voxtral"], upstreams["kokoro"])
    with TestClient(mod.app) as client:
        yield mod, client


def test_health_ok(gw):
    _mod, client = gw
    r = client.get("/health")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok"
    assert body["backend"] == "voxtral-kokoro"
    assert body["voxtral"]["ok"] and body["kokoro"]["ok"]
    assert body["mode"] == "turn-based"


def test_health_degraded(upstreams):
    mod = load_gateway(upstreams["voxtral"], "http://127.0.0.1:1")
    with TestClient(mod.app) as client:
        r = client.get("/health")
    assert r.status_code == 503
    assert r.json()["status"] == "degraded"
    assert r.json()["kokoro"]["ok"] is False


def test_voice_mapping():
    mod = load_gateway("http://127.0.0.1:1", "http://127.0.0.1:1")
    assert mod._voice_for("NATF0.pt") == "pf_dora"
    assert mod._voice_for("VARF2.pt") == "pf_dora"
    assert mod._voice_for("NATM0.pt") == "pm_alex"
    assert mod._voice_for("VARM0.pt") == "pm_santa"
    assert mod._voice_for("pm_santa") == "pm_santa"
    assert mod._voice_for("") == "pf_dora"
    assert mod._voice_for("desconhecida") == "pf_dora"


def test_turn(gw):
    _mod, client = gw
    r = client.post(
        "/v1/voice/turn",
        files={"audio": ("turn.wav", make_wav(), "audio/wav")},
        data={"system_prompt": "Você é o Scout.", "voice_prompt": "NATM0.pt", "language": "pt", "speak": "true"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["transcript"] == "Qual é a capital do Brasil?"
    assert body["text"] == "Brasília."
    assert body["voice"] == "pm_alex"
    assert body["audio_b64"]
    assert body["timings"]["total_s"] >= 0
    assert body["audio_sample_rate"] == 24000


def test_turn_tool_call_and_continue(gw):
    _mod, client = gw
    tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}]
    r = client.post(
        "/v1/voice/turn",
        files={"audio": ("turn.wav", make_wav(), "audio/wav")},
        data={"system_prompt": "Você é o Scout.", "tools": json.dumps(tools), "speak": "false"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["tool_calls"][0]["function"]["name"] == "get_weather"
    assert "audio_b64" not in body

    r = client.post("/v1/voice/continue", json={
        "messages": [
            {"role": "system", "content": "Você é o Scout."},
            {"role": "user", "content": body["transcript"]},
            {"role": "assistant", "content": "", "tool_calls": body["tool_calls"]},
            {"role": "tool", "tool_call_id": "call_1", "name": "get_weather", "content": "{}"},
        ],
        "tools": tools,
        "voice_prompt": "VARM0.pt",
        "speak": True,
    })
    assert r.status_code == 200, r.text
    assert r.json()["voice"] == "pm_santa"
    assert r.json()["audio_b64"]


def test_transcribe(gw):
    _mod, client = gw
    r = client.post(
        "/v1/voice/transcribe",
        files={"audio": ("turn.wav", make_wav(), "audio/wav")},
        data={"language": "pt"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["text"] == "Qual é a capital do Brasil?"
    assert r.json()["audio_s"] == pytest.approx(1.0, abs=0.01)


def test_chat_proxy(gw):
    _mod, client = gw
    r = client.post("/v1/chat/completions", json={
        "model": "voxtral", "messages": [{"role": "user", "content": "oi"}],
    })
    assert r.status_code == 200, r.text
    assert r.json()["choices"][0]["message"]["content"] == "Brasília."


def test_speech_proxy_maps_voice(gw):
    _mod, client = gw
    r = client.post("/v1/audio/speech", json={"input": "olá", "voice": "VARM0.pt"})
    assert r.status_code == 200, r.text
    assert r.content.startswith(b"RIFF")
    assert FakeKokoro.last_body["voice"] == "pm_santa"


def test_invalid_tools_json(gw):
    _mod, client = gw
    r = client.post(
        "/v1/voice/turn",
        files={"audio": ("turn.wav", make_wav(), "audio/wav")},
        data={"tools": "{not-json"},
    )
    assert r.status_code == 400
    assert "tools" in r.json()["detail"]


def test_rejects_non_wav(gw):
    _mod, client = gw
    r = client.post("/v1/voice/turn", files={"audio": ("turn.wav", b"hello", "audio/wav")})
    assert r.status_code == 415


def test_rejects_empty_audio(gw):
    _mod, client = gw
    r = client.post("/v1/voice/turn", files={"audio": ("turn.wav", b"", "audio/wav")})
    assert r.status_code == 400


def test_rejects_long_audio(gw, monkeypatch):
    mod, client = gw
    monkeypatch.setattr(mod, "MAX_AUDIO_S", 1.0)
    r = client.post(
        "/v1/voice/turn",
        files={"audio": ("turn.wav", make_wav(1.5), "audio/wav")},
    )
    assert r.status_code == 413


def test_rejects_large_upload(gw, monkeypatch):
    mod, client = gw
    monkeypatch.setattr(mod, "MAX_UPLOAD_BYTES", 16)
    r = client.post(
        "/v1/voice/turn",
        files={"audio": ("turn.wav", make_wav(), "audio/wav")},
    )
    assert r.status_code == 413


def test_models(gw):
    _mod, client = gw
    body = client.get("/v1/models").json()
    ids = {m["id"] for m in body["data"]}
    assert "voxtral-small-24b-2507-q4_k_m" in ids
    assert "kokoro-82m" in ids
