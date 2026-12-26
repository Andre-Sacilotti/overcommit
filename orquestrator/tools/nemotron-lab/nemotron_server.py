#!/usr/bin/env python3
"""
HTTP wrapper around `llama-voicechat --serve` (NemotronLabs VoiceChat 11B).

The upstream tool is a single-timeline, full-duplex speech-to-speech model.  It
has no chat template and no way to replay history: a session is one process with
one 12.5 Hz timeline.  This wrapper keeps that process alive, serialises turns
(one at a time), and exposes a small HTTP API for the scheduler:

    GET  /health
    POST /v1/voice/turn       multipart: audio=<wav>, system=<optional text>
    POST /v1/voice/continue   json: {"tool_response": "..."}
    POST /v1/voice/reset
    GET  /v1/voice/state

A tool call blocks the child process on stdin (upstream design).  When the JSON
event `tool_call` arrives we return the HTTP response immediately with
`"pending": true`; the child stays blocked until `/v1/voice/continue` writes the
`tool_response` line.  While a call is pending, new turns are rejected with 409.

Notes
-----
* English-only model; `transcript` is the assistant's own text (the model does
  not expose a separate user ASR transcript).  It mirrors `text`.
* The system prompt is written into the perception channel at 80 ms/token, so a
  long tool list is expensive both in timeline and wall-clock time.  Keep it
  short; see docs/voice-models-nemotron.md.
* Test port is 8996 because 8997 is used by tools/voice-lab/voice_gateway.py.
"""

from __future__ import annotations

import argparse
import atexit
import base64
import json
import logging
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel

LOG = logging.getLogger("nemotron")

DEFAULT_SYSTEM = "You are a helpful voice assistant. Answer in English, briefly."
SAMPLE_RATE = 22050  # VoiceChat TTS output; input is resampled to this too.


# --------------------------------------------------------------------------- cfg
def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


class Config:
    def __init__(self) -> None:
        home = Path.home()
        mdir = Path(
            _env(
                "NEMOTRON_MODEL_DIR",
                str(home / "strata/models/nemotron-voicechat-11b-gguf/llamacpp"),
            )
        )
        self.bin = Path(
            _env(
                "NEMOTRON_BIN",
                str(home / "strata/services/llama-voicechat.cpp/build/bin/llama-voicechat"),
            )
        )
        self.model_dir = mdir
        self.model = Path(
            _env("NEMOTRON_MODEL", str(mdir / "nemotron_voicechat_11b-stt-llm-Q4_0.gguf"))
        )
        self.mmproj = Path(
            _env("NEMOTRON_MMPROJ", str(mdir / "mmproj-voicechat-perception-Q4_0.gguf"))
        )
        self.tts = Path(_env("NEMOTRON_TTS", str(mdir / "voicechat-tts-Q4_0.gguf")))
        self.host = _env("NEMOTRON_HOST", "127.0.0.1")
        self.port = _env_int("NEMOTRON_PORT", 8997)
        self.device = _env("NEMOTRON_DEVICE", "CUDA0")
        self.tts_device = _env("NEMOTRON_TTS_DEVICE", "CUDA0")
        self.ngl = _env_int("NEMOTRON_NGL", 99)
        self.ctx = _env_int("NEMOTRON_CTX", 4096)
        self.threads = _env_int("NEMOTRON_THREADS", 12)
        self.session_seconds = _env_int("NEMOTRON_SESSION_SECONDS", 180)
        self.extra_decoding_seconds = _env_int("NEMOTRON_EXTRA_DECODING_SECONDS", 30)
        self.system = _env("NEMOTRON_SYSTEM", DEFAULT_SYSTEM)
        self.system_file = _env("NEMOTRON_SYSTEM_FILE", "")
        if self.system_file and Path(self.system_file).is_file():
            self.system = Path(self.system_file).read_text(encoding="utf-8").strip()
        self.load_timeout = _env_int("NEMOTRON_LOAD_TIMEOUT", 900)
        self.turn_timeout = _env_float("NEMOTRON_TURN_TIMEOUT", 900.0)
        self.no_barge = _env("NEMOTRON_NO_BARGE", "1") != "0"
        self.force_bos = _env("NEMOTRON_FORCE_BOS", "1") != "0"
        self.no_spawn = _env("NEMOTRON_NO_SPAWN", "0") == "1"
        self.state_dir = Path(
            _env(
                "NEMOTRON_STATE_DIR",
                str(Path(_env("XDG_STATE_HOME", str(home / ".local/state"))) / "orquestrator"),
            )
        )
        self.work_dir = Path(_env("NEMOTRON_WORK_DIR", str(self.state_dir / "nemotron")))
        self.log_dir = Path(_env("NEMOTRON_LOG_DIR", str(self.state_dir / "logs")))
        self.child_log = Path(_env("NEMOTRON_CHILD_LOG", str(self.log_dir / "nemotron-child.log")))
        self.event_log = Path(_env("NEMOTRON_EVENT_LOG", str(self.log_dir / "nemotron-events.jsonl")))
        self.keep_audio = _env("NEMOTRON_KEEP_AUDIO", "1") != "0"
        self.extra_args = _env("NEMOTRON_EXTRA_ARGS", "").split()
        self.model_name = _env("NEMOTRON_NAME", "nemotron-voicechat-11b")
        for p in (self.work_dir, self.log_dir):
            p.mkdir(parents=True, exist_ok=True)

    def cmd(self) -> list[str]:
        args = [
            str(self.bin),
            "-m", str(self.model),
            "--mmproj", str(self.mmproj),
            "--tts", str(self.tts),
            "--serve",
            "-c", str(self.ctx),
            "-ngl", str(self.ngl),
            "-t", str(self.threads),
            "--session-seconds", str(self.session_seconds),
            "--extra-decoding-seconds", str(self.extra_decoding_seconds),
        ]
        if self.device:
            args += ["--device", self.device]
        if self.tts_device:
            args += ["--tts-device", self.tts_device]
        args += self.extra_args
        return args


# ------------------------------------------------------------------------ engine
class EngineError(RuntimeError):
    pass


class TurnTimeout(EngineError):
    pass


class Engine:
    """Owns the child `llama-voicechat --serve` process and its JSON-lines I/O."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.proc: Optional[subprocess.Popen[str]] = None
        self.q: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self.ready = threading.Event()
        self.lock = threading.Lock()          # one command/turn at a time
        self.start_lock = threading.Lock()
        self.pending: Optional[dict[str, Any]] = None
        self.turn: Optional[dict[str, Any]] = None
        self.turns = 0
        self.session_t = 0
        self.last_error: Optional[str] = None
        self.ready_info: dict[str, Any] = {}
        self.system_sent = False
        self.started_at: Optional[float] = None
        self._stderr_fh = None
        self._reader: Optional[threading.Thread] = None
        self._stopping = False
        self._event_fh = None

    # -- lifecycle ---------------------------------------------------------
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def ensure_started(self) -> None:
        if self.cfg.no_spawn:
            raise EngineError("model spawning disabled (NEMOTRON_NO_SPAWN=1)")
        if self.alive() and self.ready.is_set():
            return
        with self.start_lock:
            if self.alive() and self.ready.is_set():
                return
            self._start_locked()

    def start_background(self) -> None:
        if self.cfg.no_spawn:
            LOG.warning("NEMOTRON_NO_SPAWN=1: wrapper only, model will not start")
            return
        threading.Thread(target=self._start_bg, name="nemotron-start", daemon=True).start()

    def _start_bg(self) -> None:
        try:
            with self.start_lock:
                self._start_locked()
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"start failed: {exc}"
            LOG.exception("model start failed")

    def _start_locked(self) -> None:
        for p in (self.cfg.bin, self.cfg.model, self.cfg.mmproj, self.cfg.tts):
            if not p.is_file():
                raise EngineError(f"missing file: {p}")
        if self.alive():
            self.stop()
        if self.cfg.event_log.exists() and self.cfg.event_log.stat().st_size > 64 * 1024 * 1024:
            self.cfg.event_log.rename(self.cfg.event_log.with_suffix(".jsonl.1"))
        self.q = queue.Queue()
        self.ready.clear()
        self.ready_info = {}
        self.last_error = None
        self.system_sent = False
        self._stopping = False
        env = os.environ.copy()
        if self.cfg.no_barge:
            env["VC_NO_BARGE"] = "1"
        if self.cfg.force_bos:
            env["VC_FORCE_BOS"] = "1"
        env.setdefault("GGML_CUDA_DISABLE_GRAPHS", "0")
        LOG.info("starting: %s", " ".join(self.cfg.cmd()))
        self._stderr_fh = open(self.cfg.child_log, "a", encoding="utf-8", buffering=1)
        self._stderr_fh.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} start =====\n")
        self._stderr_fh.flush()
        self.proc = subprocess.Popen(
            self.cfg.cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr_fh,
            text=True,
            bufsize=1,
            env=env,
        )
        self.started_at = time.time()
        self._reader = threading.Thread(target=self._read_loop, args=(self.proc,), name="nemotron-events", daemon=True)
        self._reader.start()
        t0 = time.monotonic()
        while time.monotonic() - t0 < self.cfg.load_timeout:
            if self.ready.wait(0.5):
                LOG.info("model ready in %.1fs: %s", time.monotonic() - t0, self.ready_info)
                return
            if not self.alive():
                raise EngineError(f"llama-voicechat exited during load (code {self.proc.returncode}); see {self.cfg.child_log}")
        raise EngineError(f"model not ready after {self.cfg.load_timeout}s")

    def stop(self) -> None:
        self._stopping = True
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write('{"cmd":"quit"}\n')
                    proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
        self.proc = None
        self.ready.clear()
        if self._stderr_fh:
            try:
                self._stderr_fh.close()
            except OSError:
                pass
            self._stderr_fh = None

    # -- child I/O ---------------------------------------------------------
    def _read_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    LOG.warning("non-json stdout: %s", line[:300])
                    continue
                self._observe(ev)
                self.q.put(ev)
        except Exception:  # noqa: BLE001
            LOG.exception("reader failed")
        finally:
            self.ready.clear()
            self.q.put({"kind": "_exit", "code": proc.poll()})

    def _observe(self, ev: dict[str, Any]) -> None:
        kind = ev.get("kind", "")
        if "t" in ev and isinstance(ev["t"], int):
            self.session_t = ev["t"]
        if kind == "ready":
            self.ready_info = ev
            self.ready.set()
        elif kind == "turn_start":
            self.turns = max(self.turns, int(ev.get("turn", 0)))
        elif kind == "assistant_text_delta":
            if self.turn is not None:
                self.turn["text"] += str(ev.get("delta", ""))
        elif kind == "function_delta":
            if self.turn is not None:
                self.turn["function"] += str(ev.get("delta", ""))
        elif kind == "tool_call":
            raw = str(ev.get("text", ""))
            if self.turn is not None:
                self.turn["tool_calls"].append(raw)
                self.turn["pending"] = True
        elif kind == "tool_response":
            if self.turn is not None:
                self.turn["tool_responses"].append(str(ev.get("text", "")))
        elif kind == "audio":
            if self.turn is not None:
                self.turn["audio_path"] = str(ev.get("path", ""))
                self.turn["audio_seconds"] = float(ev.get("seconds", 0.0))
                self.turn["audio_ms"] = int(ev.get("ms", 0))
        elif kind == "turn_end":
            if self.turn is not None:
                self.turn["end"] = ev
                self.turn["frames"] = ev.get("frames")
                self.turn["spoken"] = ev.get("spoken")
                self.turn["ms_child"] = ev.get("ms")
                if ev.get("failed"):
                    self.turn["failed"] = True
            self.turns = max(self.turns, int(ev.get("turn", 0)))
        elif kind == "error":
            self.last_error = str(ev.get("message", ""))
            LOG.warning("child error: %s", self.last_error)
        elif kind == "bye":
            self.ready.clear()

        if self._event_fh is None:
            self._event_fh = open(self.cfg.event_log, "a", encoding="utf-8", buffering=1)
        try:
            self._event_fh.write(json.dumps({"ts": time.time(), **ev}, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def send(self, obj: dict[str, Any]) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            raise EngineError("llama-voicechat is not running")
        try:
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise EngineError(f"cannot write to llama-voicechat: {exc}") from exc

    def wait_for(self, kinds: set[str], timeout: float) -> dict[str, Any]:
        """Read events until one of `kinds`.  Returns that event."""
        end = time.monotonic() + timeout
        while True:
            remain = end - time.monotonic()
            if remain <= 0:
                raise TurnTimeout(f"no {sorted(kinds)} within {timeout:.0f}s")
            try:
                ev = self.q.get(timeout=min(remain, 1.0))
            except queue.Empty:
                if not self.alive():
                    raise EngineError(f"llama-voicechat died (code {self.proc.returncode if self.proc else '?'})")
                continue
            kind = ev.get("kind", "")
            if kind == "_exit":
                raise EngineError(f"llama-voicechat exited (code {ev.get('code')}); see {self.cfg.child_log}")
            if kind in kinds:
                return ev

    # -- one turn ----------------------------------------------------------
    def _reset_turn(self) -> dict[str, Any]:
        self.turn = {
            "text": "",
            "function": "",
            "tool_calls": [],
            "tool_responses": [],
            "pending": False,
            "audio_path": "",
            "audio_seconds": 0.0,
            "audio_ms": 0,
            "frames": None,
            "spoken": None,
            "ms_child": None,
            "failed": False,
            "end": None,
            "started": time.monotonic(),
        }
        return self.turn

    def run_turn(self, wav: Path, out: Path, system: Optional[str]) -> dict[str, Any]:
        if not self.lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="busy: another turn is in progress")
        try:
            if self.pending is not None:
                raise HTTPException(status_code=409, detail="a tool call is pending; POST /v1/voice/continue")
            self.ensure_started()
            if not self.ready.is_set():
                raise HTTPException(status_code=503, detail="model is not ready")
            if self.turns == 0 and not self.system_sent:
                self._send_system((system or self.cfg.system or "").strip())
            self._reset_turn()
            self.send({"cmd": "turn", "audio": str(wav), "out": str(out)})
            ev = self.wait_for({"turn_end", "tool_call"}, self.cfg.turn_timeout)
            if ev.get("kind") == "tool_call":
                return self._pending_response()
            return self._final_response()
        except TurnTimeout as exc:
            LOG.error("turn timeout: %s", exc)
            self._abort_child()
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        finally:
            self.lock.release()

    def continue_turn(self, tool_response: str) -> dict[str, Any]:
        if not self.lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="busy: another turn is in progress")
        try:
            if self.pending is None:
                raise HTTPException(status_code=409, detail="no tool call is pending")
            if not self.alive():
                raise HTTPException(status_code=503, detail="llama-voicechat is not running")
            self.turn = self.pending["turn"]
            self.pending = None
            self.q = queue.Queue()  # drop stale progress events from before the call
            self.send({"cmd": "tool_response", "text": tool_response})
            ev = self.wait_for({"turn_end", "tool_call"}, self.cfg.turn_timeout)
            if ev.get("kind") == "tool_call":
                return self._pending_response()
            return self._final_response()
        except TurnTimeout as exc:
            LOG.error("continue timeout: %s", exc)
            self._abort_child()
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        finally:
            self.lock.release()

    def _send_system(self, text: str) -> None:
        if self.turns != 0 or self.system_sent:
            LOG.warning("system prompt ignored: the timeline already has turns")
            return
        if not text:
            self.system_sent = True
            return
        t0 = time.monotonic()
        self.send({"cmd": "system", "text": text})
        self.wait_for({"system"}, max(60.0, self.cfg.turn_timeout / 4))
        self.system_sent = True
        LOG.info("system prompt applied in %.1fs (%d chars)", time.monotonic() - t0, len(text))

    def _pending_response(self) -> dict[str, Any]:
        t = self.turn
        assert t is not None
        self.pending = {"turn": t}
        LOG.info("tool call pending: %s", t["tool_calls"][-1][:200])
        return self._response(pending=True, t=t)

    def _final_response(self) -> dict[str, Any]:
        t = self.turn
        assert t is not None
        self.pending = None
        return self._response(pending=False, t=t)

    def _response(self, pending: bool, t: dict[str, Any]) -> dict[str, Any]:
        ms = (time.monotonic() - t["started"]) * 1000.0
        wav_path = Path(t["audio_path"]) if t.get("audio_path") else None
        audio_b64 = None
        seconds = float(t.get("audio_seconds") or 0.0)
        if wav_path and wav_path.is_file():
            try:
                audio_b64 = base64.b64encode(wav_path.read_bytes()).decode("ascii")
                seconds = wav_duration(wav_path) or seconds
            except OSError as exc:
                LOG.warning("cannot read output wav %s: %s", wav_path, exc)
        text = clean_text(t["text"])
        return {
            "ok": not t.get("failed", False),
            "model": self.cfg.model_name,
            "language": "en",
            "turn": self.turns,
            "session_t": self.session_t,
            "transcript": text,
            "text": text,
            "tool_calls": [parse_tool_call(c) for c in t["tool_calls"]],
            "tool_calls_raw": t["tool_calls"],
            "pending": pending,
            "audio_b64": audio_b64,
            "audio_seconds": round(seconds, 3),
            "audio_sample_rate": SAMPLE_RATE,
            "audio_path": str(wav_path) if (self.cfg.keep_audio and wav_path) else None,
            "ms": int(ms),
            "rtf": round(ms / 1000.0 / seconds, 3) if seconds > 0 else None,
            "frames": t.get("frames"),
            "spoken": t.get("spoken"),
            "failed": bool(t.get("failed")),
            "error": self.last_error,
            "transcript_note": "duplex model: transcript == the assistant's generated text; no separate user ASR text is exposed",
        }

    def _abort_child(self) -> None:
        """A timed-out turn cannot be interrupted; kill and let the next call reload."""
        self.pending = None
        try:
            self.stop()
        finally:
            self.q = queue.Queue()
            self.last_error = "turn timed out; model process was restarted"
            self.start_background()

    def reset(self) -> dict[str, Any]:
        if not self.lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="busy")
        try:
            if self.pending is not None:
                # the child is blocked; reset is not possible until a response
                raise HTTPException(status_code=409, detail="a tool call is pending; POST /v1/voice/continue")
            if self.alive():
                self.q = queue.Queue()
                self.send({"cmd": "reset"})
                self.wait_for({"reset"}, 30)
            self.turns = 0
            self.session_t = 0
            self.system_sent = False
            self.last_error = None
            self.turn = None
            return {"ok": True, "reset": True}
        finally:
            self.lock.release()

    def state(self) -> dict[str, Any]:
        return {
            "ok": self.alive(),
            "ready": self.ready.is_set() and self.alive(),
            "pid": self.proc.pid if self.proc else None,
            "turns": self.turns,
            "session_t": self.session_t,
            "busy": self.lock.locked(),
            "pending": self.pending is not None,
            "last_error": self.last_error,
            "model_dir": str(self.cfg.model_dir),
            "device": self.cfg.device,
            "tts_device": self.cfg.tts_device,
            "ngl": self.cfg.ngl,
            "ctx": self.cfg.ctx,
            "system_prompt_chars": len(self.cfg.system),
            "child_log": str(self.cfg.child_log),
            "event_log": str(self.cfg.event_log),
            "ready_info": self.ready_info,
            "uptime_s": round(time.time() - self.started_at, 1) if self.started_at else None,
        }


# ------------------------------------------------------------------------- utils
def wav_duration(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except (wave.Error, OSError):
        return 0.0


def ensure_wav(src: Path, dst: Path) -> Path:
    """Accept WAV/MP3/WebM/... and hand the model 22.05 kHz mono PCM."""
    if src == dst:
        return dst
    try:
        with wave.open(str(src), "rb") as w:
            if w.getnchannels() == 1 and w.getframerate() == SAMPLE_RATE:
                shutil_copy(src, dst)
                return dst
    except (wave.Error, OSError):
        pass
    ffmpeg = shutil_which("ffmpeg")
    if not ffmpeg:
        if src.suffix.lower() == ".wav":
            shutil_copy(src, dst)
            return dst
        raise HTTPException(status_code=400, detail="ffmpeg not found and upload is not WAV")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
           "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(dst)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not dst.is_file():
        raise HTTPException(status_code=400, detail=f"cannot decode audio: {proc.stderr[-400:]}")
    return dst


def shutil_which(name: str) -> Optional[str]:
    from shutil import which
    return which(name)


def shutil_copy(src: Path, dst: Path) -> None:
    from shutil import copyfile
    copyfile(src, dst)


_TOOL_TAG = re.compile(r"</?(?:TOOLCALL|AVAILABLE_TOOLS|TOOL_RESPONSE)>", re.IGNORECASE)
_SPECIAL = re.compile(r"</?s>|<pad>|<SPECIAL_\d+>")


def clean_text(text: str) -> str:
    return _SPECIAL.sub("", text).strip()


def parse_tool_call(raw: str) -> dict[str, Any]:
    """Best-effort normalisation of the function-channel text (keeps `raw`)."""
    cleaned = _TOOL_TAG.sub("", raw).strip()
    out: dict[str, Any] = {"raw": raw.strip()}
    try:
        data = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError):
        data = None
    if isinstance(data, list) and data:
        data = data[0]
    if isinstance(data, dict):
        out["name"] = data.get("name") or data.get("tool") or data.get("function")
        args = data.get("arguments", data.get("parameters", data.get("args")))
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                pass
        out["arguments"] = args if args is not None else {}
        if isinstance(out["name"], dict):  # {"function":{"name":...}}
            fn = out["name"]
            out["name"] = fn.get("name")
            out["arguments"] = fn.get("arguments", out["arguments"])
    else:
        # The model occasionally drops the colon in `"arguments": {...}`
        # (observed on the RTX 3060 run), so fall back to a tolerant scan.
        m = re.search(r'"name"\s*:?\s*"([^"]+)"', cleaned)
        out["name"] = m.group(1) if m else None
        out["arguments"] = None
        m = re.search(r'"arguments"?\s*:?\s*(\{.*?\})\s*}?\s*]?\s*$', cleaned, re.S)
        if m:
            try:
                out["arguments"] = json.loads(m.group(1))
            except json.JSONDecodeError:
                out["arguments"] = m.group(1)
    return out


# --------------------------------------------------------------------------- app
CFG = Config()
ENGINE = Engine(CFG)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ENGINE.start_background()
    yield
    ENGINE.stop()


app = FastAPI(title="Nemotron VoiceChat 11B", version="1.0", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, Any]:
    st = ENGINE.state()
    st["service"] = "nemotron-voicechat"
    st["backend"] = "nemotron-voicechat-11b"
    st["protocol"] = "http-jsonl"
    st["limits"] = {
        "one_turn_at_a_time": True,
        "language": "en",
        "sample_rate": SAMPLE_RATE,
        "session_seconds": CFG.session_seconds,
        "turn_timeout_s": CFG.turn_timeout,
    }
    return st


@app.get("/v1/voice/state")
def state() -> dict[str, Any]:
    return ENGINE.state()


@app.get("/v1/models")
def models() -> dict[str, Any]:
    return {"object": "list", "data": [{"id": CFG.model_name, "object": "model", "owned_by": "nvidia",
                                        "language": "en", "mode": "full-duplex-speech-to-speech"}]}


@app.post("/v1/voice/turn")
async def voice_turn(
    audio: UploadFile = File(...),
    system: Optional[str] = Form(None),
) -> JSONResponse:
    if ENGINE.lock.locked():
        raise HTTPException(status_code=409, detail="busy: one turn at a time")
    turn_id = uuid.uuid4().hex[:12]
    raw = CFG.work_dir / f"in-{turn_id}.upload{Path(audio.filename or 'in.wav').suffix or '.wav'}"
    wav = CFG.work_dir / f"in-{turn_id}.wav"
    out = CFG.work_dir / f"out-{turn_id}.wav"
    try:
        data = await audio.read()
        if not data:
            raise HTTPException(status_code=400, detail="empty audio upload")
        if len(data) > 40 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="audio larger than 40 MB")
        raw.write_bytes(data)
        ensure_wav(raw, wav)
        try:
            result = ENGINE.run_turn(wav, out, system)
        except EngineError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return JSONResponse(result)
    finally:
        for p in (raw,):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        if not CFG.keep_audio:
            for p in (wav, out):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass


class ContinueBody(BaseModel):
    tool_response: Optional[str] = None
    text: Optional[str] = None


@app.post("/v1/voice/continue")
def voice_continue(body: ContinueBody) -> JSONResponse:
    answer = body.tool_response if body.tool_response is not None else body.text
    if answer is None:
        raise HTTPException(status_code=400, detail="send {'tool_response': '...'}")
    try:
        return JSONResponse(ENGINE.continue_turn(answer))
    except EngineError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/v1/voice/reset")
def voice_reset() -> JSONResponse:
    return JSONResponse(ENGINE.reset())


def main() -> None:
    parser = argparse.ArgumentParser(description="HTTP wrapper for Nemotron VoiceChat 11B (llama-voicechat --serve)")
    parser.add_argument("--host", default=CFG.host)
    parser.add_argument("--port", type=int, default=CFG.port)
    parser.add_argument("--log-level", default=os.environ.get("NEMOTRON_LOG_LEVEL", "info"))
    args = parser.parse_args()

    handler_file = logging.FileHandler(CFG.log_dir / "nemotron-server.log", encoding="utf-8")
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    handler_file.setFormatter(fmt)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        handlers=[handler_file])
    LOG.info("config: %s", json.dumps({k: str(v) for k, v in vars(CFG).items() if not isinstance(v, Path)}, default=str))
    LOG.info("cmd: %s", " ".join(CFG.cmd()))
    atexit.register(ENGINE.stop)
    signal.signal(signal.SIGTERM, lambda *_: (ENGINE.stop(), sys.exit(0)))
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level, access_log=True, log_config=None)


if __name__ == "__main__":
    main()
