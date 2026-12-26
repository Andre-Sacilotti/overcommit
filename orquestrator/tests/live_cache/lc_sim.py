"""MODELO OFFLINE da politica de cache do motor + pilha HTTP falsa, SO para validar a suite sem tocar no engine.

NAO e o engine e NAO substitui o teste ao vivo: e uma reimplementacao em Python (por leitura de
src/ik2/ik2_main.cu, blocos park_out / park_in / decisao `const bool same` / anel de snapshots / ramo cancelled)
da decisao de cache, para provar que os cenarios (a) passam num motor "ideal", (b) PEGAM o bug conhecido do cenario 4
num motor "legacy" e (c) acusam saida diferente num motor "corrupt". Nao modela RAM/disco: o park e so de slots.

Perfis (lc_sim.PROFILES):
  ideal   : snapshot no ponto da copia de volta, rota da copia do park, reenvio identico reaproveita len-1,
            cancelamento no prefill restaura o estado anterior, snapshot extra na cauda (len-64).
  legacy  : o motor ANTES do conserto: o anel fica vazio depois da copia de volta (cenario 4: cache 0), reenvio
            identico e cancelamento no prefill fazem reset(), sem snapshot extra.
  corrupt : como ideal, mas qualquer saida produzida depois de restaurar de snapshot/park sai diferente.

A pilha (SimStack) serve, numa porta efemera de 127.0.0.1: POST /v1/chat/completions (stream e nao-stream, cancelamento
por desconexao, dup_guard REAL de orq/dupguard.py, orq.db, coder-ink.log, events.jsonl), GET /api/live e GET /park.
"""
from __future__ import annotations

import copy
import json
import os
import queue
import re
import select
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MODEL = "Inkling-2-Mini (UD-Q4_K_XL)"   # o id do modelo no orquestrador (nome real, sem codinome)

ORQ_ROOT = Path(__file__).resolve().parents[2]

PARK_N = 4
PARK_MIN = 4096
PARK_WIN = 2048
RING = 8
CHUNK = 2048

REQUESTS_SCHEMA = """CREATE TABLE requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, model TEXT NOT NULL, aux INTEGER NOT NULL DEFAULT 0,
    stream INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'ok', http_status INTEGER, queue_s REAL,
    ttft_s REAL, total_s REAL, prompt_tokens INTEGER, completion_tokens INTEGER, cache_read_tokens INTEGER,
    cache_write_tokens INTEGER, prefill_tps REAL, decode_tps REAL, error TEXT)"""


@dataclass
class Profile:
    name: str
    snap_on_take: bool
    pp_route: bool
    resend_ok: bool
    cancel_rollback: bool
    tail_snap: int
    corrupt: bool = False


PROFILES = {
    "ideal": Profile("ideal", True, True, True, True, 64),
    "legacy": Profile("legacy", False, False, False, False, 0),
    "corrupt": Profile("corrupt", True, True, True, True, 64, corrupt=True),
}

_TOK = re.compile(r"<\|[a-z]+\|>|\d|[A-Za-z]+|[^\w\s]|\n")
EOS = zlib.crc32(b"<|eos|>")


def tok_ids(text: str) -> list[int]:
    return [zlib.crc32(t.encode()) for t in _TOK.findall(text)]


def render(messages: list[dict], tools: bool) -> str:
    out = ["<|sys|>", "tools:read(path)" if tools else "", "<|end|>"]
    for m in messages:
        out.append(f"<|{m.get('role')}|>")
        out.append(str(m.get("content") or ""))
        for tc in m.get("tool_calls") or []:
            out.append("call:" + json.dumps(tc.get("function") or {}, sort_keys=True))
        out.append("<|end|>")
    out.append("<|assistant|>")
    return "".join(out)


def common(a: list[int], b: list[int]) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


@dataclass
class Slot:
    used: bool = False
    stamp: int = 0
    hist: list = field(default_factory=list)
    pt0: int = -1
    pt1: int = -1
    last_ok: bool = False
    conv: int = 0
    sub: bool = False


class SimEngine:
    def __init__(self, profile: Profile):
        self.p = profile
        self.hist: list[int] = []
        self.snaps = [-1] * RING
        self.snap_next = 0
        self.parked = [Slot() for _ in range(PARK_N)]
        self.park_cur = -1
        self.park_dirty = 0
        self.cur_conv = 0
        self.cur_sub = False
        self.last_ok = False
        self.clock = 0
        self.tot = {"ins": 0, "outs": 0, "drops": 0, "evicts": 0, "noroom": 0}
        self.events: list[str] = []
        self.restored = False

    # -- estado
    def reset(self) -> None:
        self.hist = []
        self.snaps = [-1] * RING
        self.snap_next = 0
        self.last_ok = False
        self.park_cur = -1

    def _drop(self, i: int) -> None:
        self.parked[i] = Slot()
        if self.park_cur == i:
            self.park_cur = -1

    def _ev(self, msg: str) -> None:
        self.events.append(msg)

    def _snap(self, pos: int) -> None:
        self.snaps[self.snap_next] = pos
        self.snap_next = (self.snap_next + 1) % RING

    # -- park
    def _park_out(self, keep: int) -> bool:
        n = len(self.hist)
        si = self.park_cur
        if si < 0:
            free = [i for i, s in enumerate(self.parked) if not s.used]
            if free:
                si = free[0]
            else:
                cands = [i for i in range(PARK_N) if i != keep]
                if not cands:
                    return False
                si = min(cands, key=lambda i: (not self.parked[i].sub, self.parked[i].stamp))
                if self.cur_sub and not self.parked[si].sub:
                    return False
                self._ev(f"gave up a parked {'subagent' + chr(39) + 's conversation' if self.parked[si].sub else 'conversation'} "
                         f"of {len(self.parked[si].hist)} positions (the least recently used)")
                self._drop(si)
                self.tot["evicts"] += 1
        P = self.parked[si]
        P.conv, P.sub = self.cur_conv, self.cur_sub
        same = si == self.park_cur
        d0 = min(self.park_dirty, len(P.hist)) if same else 0
        top = max([p for p in self.snaps if 0 <= p < n] + [-1])
        P.pt0, P.pt1 = n, top
        P.hist = list(self.hist)
        P.last_ok = self.last_ok
        self.clock += 1
        P.used, P.stamp = True, self.clock
        self.park_cur, self.park_dirty = si, n
        self.tot["outs"] += 1
        self._ev(f"out {n} positions (rows from {d0}) in 5 ms, 0.10 GiB pinned")
        return True

    def _park_in(self, si: int, pos: int) -> None:
        P = self.parked[si]
        end = pos == P.pt0
        self.hist = P.hist[:pos]
        self.last_ok = P.last_ok if end else False
        self.snaps = [-1] * RING
        self.snap_next = 0
        if self.p.snap_on_take and pos > 0:
            self._snap(pos)
        self.clock += 1
        P.stamp = self.clock
        self.park_cur, self.park_dirty = si, pos
        self.tot["ins"] += 1
        self.restored = True
        self._ev(f"in {pos} positions ({'its end' if end else 'its latest prompt'}) in 4 ms")

    def _point(self, P: Slot, ids: list[int]) -> int:
        Lb = common(P.hist, ids)
        if P.pt0 == Lb and (Lb < len(ids) or P.last_ok):
            return Lb
        if 0 <= P.pt1 <= Lb and P.pt1 < len(ids):
            return P.pt1
        if self.p.resend_ok and P.pt1 >= 0 and P.pt1 == Lb == len(ids):   # (prompt identico ao ultimo da conversa: len-1)
            return Lb - 1
        return -1

    # -- um pedido (porta de ik2_main.cu: bloco do park + anel de snapshots)
    def request(self, ids: list[int], conv: int, sub: bool, reply, max_new: int, cancel: threading.Event | None = None,
                on_progress=None, on_token=None, on_events=None, chunk_delay: float = 0.0,
                token_delay: float = 0.0) -> dict:
        self.events = []
        self.restored = False
        saved = copy.deepcopy(self.__dict__) if self.p.cancel_rollback else None
        dropped_model = False   # (a conversa do modelo descartada por este pedido nao volta se ele for cancelado)
        La = common(self.hist, ids)
        top = max(self.snaps)
        base = top if top >= 0 else len(self.hist)
        leave = base - La >= PARK_WIN and len(self.hist) >= PARK_MIN
        bi, bp = -1, -1
        for i, P in enumerate(self.parked):
            if not P.used or i == self.park_cur:
                continue
            pp = self._point(P, ids)
            if pp > bp:
                bp, bi = pp, i
        take = bi >= 0 and bp >= La + PARK_WIN
        same = base - La < PARK_WIN
        fresh = len(ids) - La
        if conv:
            for i, P in enumerate(self.parked):
                if not P.used or P.conv != conv or i == self.park_cur or (take and i == bi):
                    continue
                if len(ids) - common(P.hist, ids) < PARK_WIN:
                    continue
                self._ev(f"dropped a parked conversation of {len(P.hist)} positions (its session went on without it)")
                self._drop(i)
                self.tot["drops"] += 1
        if conv and leave and self.cur_conv == conv and fresh >= PARK_WIN:
            self._ev(f"dropped the conversation in the model, {len(self.hist)} positions (its session went on without it)")
            if self.park_cur >= 0:
                self._drop(self.park_cur)
            self.park_cur = -1
            self.tot["drops"] += 1
            dropped_model = True
        elif leave or take:
            if conv and leave and self.cur_conv == conv:
                self._ev(f"kept the conversation in the model, {len(self.hist)} positions (the request stays inside it: {fresh} new tokens)")
            if len(self.hist) >= PARK_MIN and not self._park_out(bi if take else -1):
                self._ev(f"no room for a conversation of {len(self.hist)} positions")
                self.tot["noroom"] += 1
            self.park_cur = -1
        if conv:
            self.cur_conv, self.cur_sub = conv, sub
        elif take:
            self.cur_conv, self.cur_sub = self.parked[bi].conv, self.parked[bi].sub
        elif not same:
            self.cur_conv, self.cur_sub = 0, False
        if take:
            self._park_in(bi, bp)
        L = common(self.hist, ids)
        if L < len(self.hist) or L == len(ids):
            best = max([p for p in self.snaps if 0 <= p <= L and p < len(ids)] + [-1])
            pp = -1
            if self.p.pp_route and self.park_cur >= 0 and self.parked[self.park_cur].used and \
                    not (L == len(self.hist) and L == len(ids) and self.last_ok):
                pp = self._point(self.parked[self.park_cur], ids)
            rm = best if best >= 0 else 0
            if L == len(self.hist) and L == len(ids) and self.last_ok:
                pass
            elif pp >= rm + PARK_WIN:
                self._ev(f"back to the parked copy's point at {pp} (the ring had {rm}; the request differs at {L} of {len(self.hist)})")
                self._park_in(self.park_cur, pp)
                L = len(self.hist)
            elif best >= 0:
                self.snaps = [(-1 if p > best else p) for p in self.snaps]
                self.hist = self.hist[:best]
                self.last_ok = False
                self.restored = True
                L = best
            elif self.p.resend_ok and L == len(ids) and L > 0:
                L = len(ids) - 1
                self.snaps = [(-1 if p > L else p) for p in self.snaps]
                self.hist = self.hist[:L]
                self.last_ok = False
                self.restored = True
            else:
                self.reset()
                L = 0
        cached = L
        if on_events:
            on_events(list(self.events))   # (o motor escreve as linhas `park:` antes de ler o prompt)
        # leitura do prompt, de CHUNK em CHUNK
        cancelled = False
        p0 = L
        while p0 < len(ids):
            if cancel is not None and cancel.is_set():
                cancelled = True
                break
            p0 = min(len(ids), p0 + CHUNK)
            if on_progress:
                on_progress(p0, len(ids))
            if chunk_delay:
                time.sleep(chunk_delay)
        if cancelled:
            if saved is not None and not dropped_model:
                keep_events = self.events
                self.__dict__.update(saved)
                self.events = keep_events
            else:
                self.reset()
            return {"cancelled": True, "cached": cached, "prompt": len(ids), "gen": 0, "text": "", "events": self.events}
        if L < len(ids):
            if self.p.tail_snap and len(ids) - self.p.tail_snap > L:
                self._snap(len(ids) - self.p.tail_snap)
            self.hist = list(ids)
            self._snap(len(ids))
        self.last_ok = True
        self.park_dirty = min(self.park_dirty, cached)
        # geracao
        text = reply(ids)
        if self.p.corrupt and self.restored:
            text = text + " (corrupted)"
        gen_text = text
        gen = [zlib.crc32(t.encode()) for t in re.findall(r"\S+|\s+", gen_text)][:max_new]
        out_text, n = [], 0
        pieces = re.findall(r"\S+|\s+", gen_text)
        cancelled_gen = False
        for k, g in enumerate(gen):
            if cancel is not None and cancel.is_set():
                cancelled_gen = True
                break
            self.hist.append(g)
            n += 1
            out_text.append(pieces[k])
            if on_token:
                on_token(pieces[k])
            if token_delay:
                time.sleep(token_delay)
        if not cancelled_gen and n < max_new:
            self.hist.append(EOS)
        return {"cancelled": cancelled_gen, "cached": cached, "prompt": len(ids), "gen": n, "text": "".join(out_text),
                "events": self.events, "finish": "length" if n >= max_new else "stop"}

    def park_json(self) -> dict:
        return {"n": PARK_N, "model": {"conv": str(self.cur_conv), "sub": int(self.cur_sub), "pos": len(self.hist),
                                       "slot": self.park_cur},
                "tot": dict(self.tot, wr_b=0, in_ms=0, out_ms=0, saved=0),
                "slots": [{"i": i, "used": int(s.used), "conv": str(s.conv), "sub": int(s.sub),
                           "pos": len(s.hist) if s.used else 0, "disk": 0, "ram_b": 0, "disk_b": 0, "wr_b": 0}
                          for i, s in enumerate(self.parked)]}


def sim_reply(ids: list[int], last_user: str) -> str:
    if "Count from 1 to" in last_user:
        return "\n".join(str(i) for i in range(1, 401))
    if "Copy" in last_user:
        h = zlib.crc32(b"".join(i.to_bytes(4, "little") for i in ids)) & 0xFFFFFF
        return "\n".join(f"Record copy {h:06x} line {k}" for k in range(3))
    return "OK"


# ------------------------------------------------------------------------------------------------ pilha HTTP

class SimStack:
    def __init__(self, profile: str = "ideal", tmpdir: str | None = None, chunk_delay: float = 0.15,
                 token_delay: float = 0.004, min_gap_s: float = 0.3):
        if profile not in PROFILES:
            raise SystemExit(f"perfil {profile!r} desconhecido; use {list(PROFILES)}")
        self.engine = SimEngine(PROFILES[profile])
        self.tmp = Path(tmpdir or tempfile.mkdtemp(prefix="lc_sim_", dir=os.environ.get("LC_TMPDIR") or None))
        self.db_path = str(self.tmp / "orq.db")
        self.log_path = str(self.tmp / "coder-ink.log")
        self.events_path = str(self.tmp / "events.jsonl")
        self.chunk_delay, self.token_delay, self.min_gap_s = chunk_delay, token_delay, min_gap_s
        self.lock = threading.Lock()
        self.io_lock = threading.Lock()
        self.inflight = 0
        self.waiting = 0
        self.started_engine = False
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.url = ""
        self.requests_seen = 0
        sys.path.insert(0, str(ORQ_ROOT))
        from orq.dupguard import DupGuard, empty_completion  # o guarda de VERDADE
        self.guard = DupGuard()
        self._empty = empty_completion

    # -- ciclo de vida
    def start(self) -> None:
        db = sqlite3.connect(self.db_path)
        db.execute(REQUESTS_SCHEMA)
        db.commit()
        db.close()
        Path(self.log_path).write_text("")
        Path(self.events_path).write_text("")
        stack = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):   # silencio
                pass

            def do_GET(self):
                stack._get(self)

            def do_POST(self):
                stack._post(self)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self, cleanup: bool = True) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        if cleanup:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def apply(self, env) -> None:
        env.orq_url = env.engine_url = self.url
        env.db_path, env.log_path, env.events_path = self.db_path, self.log_path, self.events_path
        env.api_key = "sim"
        env.min_gap_s = self.min_gap_s
        cfg = self.tmp / "config.yaml"                      # (o guarda de duplicata do modelo esta ligado)
        cfg.write_text(f"models:\n  \"{MODEL}\":\n    dup_guard: true\n")
        env.config_path = str(cfg)

    # -- arquivos
    def _log(self, msg: str) -> None:
        with self.io_lock, open(self.log_path, "a") as f:
            f.write(time.strftime("%H:%M:%S") + f" [maya] {msg}\n")

    def _event(self, rec: dict) -> None:
        with self.io_lock, open(self.events_path, "a") as f:
            f.write(json.dumps({"ts": round(time.time(), 3), **rec}) + "\n")

    def _row(self, **kw) -> None:
        cols = ["ts", "model", "aux", "stream", "status", "http_status", "queue_s", "ttft_s", "total_s",
                "prompt_tokens", "completion_tokens", "cache_read_tokens", "error"]
        row = {"ts": time.time(), "model": MODEL, "aux": 0, "stream": 0, "status": "ok", "http_status": 200,
               "queue_s": 0.0, "ttft_s": None, "total_s": 0.0, "prompt_tokens": None, "completion_tokens": None,
               "cache_read_tokens": None, "error": None}
        row.update(kw)
        with self.io_lock:
            db = sqlite3.connect(self.db_path)
            db.execute(f"INSERT INTO requests ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                       [row[c] for c in cols])
            db.commit()
            db.close()

    # -- GET
    def _json(self, h: BaseHTTPRequestHandler, obj: dict, status: int = 200, headers: dict | None = None) -> None:
        data = json.dumps(obj).encode()
        h.send_response(status)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            h.send_header(k, v)
        h.end_headers()
        h.wfile.write(data)

    def _get(self, h: BaseHTTPRequestHandler) -> None:
        if h.path.startswith("/api/live"):
            self._json(h, {"status": {"state": "ready", "current": MODEL,
                                      "inflight": {MODEL: self.inflight} if self.inflight else {},
                                      "waiting": [{}] * self.waiting}})
        elif h.path.startswith("/park"):
            self._json(h, {"ts": time.time(), "engine": self.engine.park_json() if self.started_engine else None,
                           "sessions": []})
        else:
            self._json(h, {"error": "not found"}, 404)

    # -- POST
    def _post(self, h: BaseHTTPRequestHandler) -> None:
        n = int(h.headers.get("Content-Length") or 0)
        body = json.loads(h.rfile.read(n) or b"{}")
        sess = h.headers.get("x-opencode-session-id")
        parent = h.headers.get("x-opencode-parent-session-id")
        msgs = body.get("messages") or []
        if body.get("tools") and sess:
            first = self.guard.check(sess, len(msgs), time.monotonic(), h.client_address[1])
            if first:
                self._event({"event": "dup_dropped", "model": MODEL, "msgs": len(msgs),
                             "first_msgs": first["first_msgs"], "gap_ms": first["gap_ms"]})
                self._json(h, self._empty(MODEL), headers={"X-Orq-Dup-Dropped": "1"})
                return
        from lc_lib import conv_hash
        conv = conv_hash(sess) if (sess and body.get("tools")) else 0
        sub = bool(parent)
        ids = tok_ids(render(msgs, bool(body.get("tools"))))
        last_user = ""
        for m in reversed(msgs):
            if m.get("role") == "user":
                last_user = str(m.get("content") or "")
                break
        max_new = int(body.get("max_tokens") or 64)
        stream = bool(body.get("stream"))
        t_enq = time.time()
        self.waiting += 1
        with self.lock:
            self.waiting -= 1
            self.inflight += 1
            self.started_engine = True
            try:
                self._run(h, ids, conv, sub, last_user, max_new, stream, t_enq)
            finally:
                self.inflight -= 1

    def _run(self, h, ids, conv, sub, last_user, max_new, stream, t_enq) -> None:
        def progress(x, y):
            self._log(f"reading the prompt: {x:,} of {y:,} tokens, 1 s so far")

        def park_lines(evs):
            for e in evs:
                self._log(f"park: {e}")

        reply = lambda i: sim_reply(i, last_user)  # noqa: E731
        t0 = time.time()
        if not stream:
            res = self.engine.request(ids, conv, sub, reply, max_new, on_progress=progress, on_events=park_lines)
            self._finish_log(res)
            self._row(stream=0, total_s=time.time() - t_enq, prompt_tokens=res["prompt"], completion_tokens=res["gen"],
                      cache_read_tokens=res["cached"] or None)
            self._json(h, {"choices": [{"index": 0, "message": {"role": "assistant", "content": res["text"]},
                                        "finish_reason": res.get("finish", "stop")}],
                           "usage": {"prompt_tokens": res["prompt"], "completion_tokens": res["gen"],
                                     "prompt_tokens_details": {"cached_tokens": res["cached"]}}})
            return
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream")
        h.end_headers()
        q: queue.Queue = queue.Queue()
        cancel = threading.Event()
        box: dict = {}

        def work():
            box["res"] = self.engine.request(ids, conv, sub, reply, max_new, cancel=cancel, on_progress=progress,
                                             on_events=park_lines, on_token=q.put, chunk_delay=self.chunk_delay, token_delay=self.token_delay)
            q.put(None)

        th = threading.Thread(target=work, daemon=True)
        th.start()
        first_tok = None
        alive = True
        while True:
            try:
                item = q.get(timeout=0.05)
            except queue.Empty:
                item = "idle"
            if item is None:
                break
            if alive and self._client_gone(h):
                alive = False
                cancel.set()
            if item == "idle":
                continue
            if alive:
                first_tok = first_tok or time.time()
                try:
                    h.wfile.write(b"data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": item}}]}).encode() + b"\n\n")
                    h.wfile.flush()
                except OSError:
                    alive = False
                    cancel.set()
        th.join()
        res = box["res"]
        self._finish_log(res)
        if not alive or res["cancelled"]:
            self._row(stream=1, status="client_gone", total_s=time.time() - t_enq)
            return
        usage = {"prompt_tokens": res["prompt"], "completion_tokens": res["gen"],
                 "prompt_tokens_details": {"cached_tokens": res["cached"]}}
        try:
            h.wfile.write(b"data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": res.get("finish", "stop")}],
                                                  "usage": usage}).encode() + b"\n\ndata: [DONE]\n\n")
            h.wfile.flush()
        except OSError:
            pass
        self._row(stream=1, total_s=time.time() - t_enq, ttft_s=(first_tok - t0) if first_tok else None,
                  prompt_tokens=res["prompt"], completion_tokens=res["gen"], cache_read_tokens=res["cached"] or None)

    @staticmethod
    def _client_gone(h) -> bool:
        try:
            r, _, _ = select.select([h.connection], [], [], 0)
            if r:
                return h.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True
        return False

    def _finish_log(self, res: dict) -> None:
        self._log(f"done: {res['gen']} tokens in 1 s (50.0 tok/s) ({'cancel' if res['cancelled'] else res.get('finish', 'stop')}, "
                  f"cancel={res['cancelled']})")
