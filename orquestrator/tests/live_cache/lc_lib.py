"""Helpers da suite de testes AO VIVO do cache (KV + estado recorrente) do Inkling-2-Mini.

Nada aqui e coletado pelo pytest do orquestrador (ver conftest.py). Contem:

  - Env: enderecos e caminhos (orquestrador :8080, wrapper do motor :18111, orq.db, Inkling-2-Mini_UD-Q4_K_XL.log, events.jsonl);
  - geracao de texto de preenchimento deterministico (~35 tokens por linha) e de mensagens;
  - Client: pedido HTTP (nao-stream/stream, cancelamento no prefill ou na geracao) + medidas (linha do orq.db,
    trecho do log do motor, GET /park) -> Result;
  - parsers puros (testados em test_lc_lib.py com arquivos sinteticos): log do motor, orq.db, /park, /api/live;
  - Ctx: contexto de um cenario (sessoes unicas, passos, checagens, modo --dry-run);
  - formatacao da tabela final.

So biblioteca padrao. A chave da API (provider.local.options.apiKey do opencode.json) so e lida de verdade na hora de
mandar pedidos e NUNCA e impressa.
"""
from __future__ import annotations

import http.client
import json
import os
import queue
import random
import re
import socket
import sqlite3
import string
import threading
import time
import traceback
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

STATE_DIR = Path.home() / ".local" / "state" / "orquestrator"
TOK_PER_LINE = 35            # medido: 420 linhas do gerador = ~14.7K tokens (Inkling-2 tokenizer)
LIVE_PORTS = (8080, 18111)   # o engine/orquestrador de verdade (LC_FORBID_LIVE=1 proibe falar com eles: testes)

TOOLS = [{"type": "function", "function": {
    "name": "read", "description": "Read a file from the workspace.",
    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}}]


# ------------------------------------------------------------------------------------------------ ambiente

@dataclass
class Env:
    orq_url: str = "http://127.0.0.1:8080"
    engine_url: str = "http://127.0.0.1:18111"
    db_path: str = str(STATE_DIR / "orq.db")
    log_path: str = str(STATE_DIR / "logs" / "Inkling-2-Mini_UD-Q4_K_XL.log")
    events_path: str = str(STATE_DIR / "events.jsonl")
    opencode_config: str = str(Path.home() / ".config" / "opencode" / "opencode.json")
    config_path: str = str(Path(__file__).resolve().parents[2] / "config.yaml")     # (so lido: dup_guard)
    model: str = "Inkling-2-Mini (UD-Q4_K_XL)"
    api_key: str = field(default="", repr=False)     # nunca impressa
    timeout_s: float = 1800.0
    min_gap_s: float = 1.0     # entre pedidos (o dup_guard descarta N-1 em < 250 ms); o --sim usa menos

    def load_key(self) -> None:
        if self.api_key:
            return
        try:
            self.api_key = json.load(open(self.opencode_config))["provider"]["local"]["options"]["apiKey"] or ""
        except Exception as e:   # sem a chave o orquestrador (sem auth) ainda atende: so avisa
            print(f"[aviso] nao li a apiKey de {self.opencode_config}: {type(e).__name__}")


def config_dup_guard(path: str, model: str) -> bool | None:
    """`dup_guard` do modelo no config.yaml do orquestrador (None: nao achou). Le por linhas, sem PyYAML. Obs.: o
    orquestrador so le o config na partida; o arquivo pode nao ser o que esta rodando."""
    block = re.compile(rf"^  [\"']?{re.escape(model)}[\"']?:\s*(#.*)?$")
    inside, val = False, None
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                if block.match(ln):
                    inside = True
                    continue
                if inside:
                    if re.match(r"^(  )?[^\s#]", ln):         # proximo modelo (ou chave de topo): acabou o bloco
                        break
                    m = re.match(r"^    dup_guard:\s*(true|false)\b", ln)
                    if m:
                        val = m.group(1) == "true"
                        break
    except OSError:
        return None
    return val


def _guard_live(url: str) -> None:
    """Rede de seguranca dos testes unitarios: LC_FORBID_LIVE=1 impede qualquer conexao com :8080/:18111."""
    if os.environ.get("LC_FORBID_LIVE") == "1":
        port = urllib.parse.urlparse(url).port
        if port in LIVE_PORTS:
            raise RuntimeError(f"LC_FORBID_LIVE=1: recusei falar com {url} (engine/orquestrador de verdade)")


# ------------------------------------------------------------------------------------------------ texto e mensagens

def new_run_id() -> str:
    return "".join(random.choice("0123456789abcdef") for _ in range(6))


def new_tag(n: int = 6) -> str:
    """Rotulo unico (letras+digitos) que entra em TODAS as linhas do preenchimento: duas conversas nao dividem prefixo."""
    return "".join(random.choice(string.ascii_uppercase + string.digits) for _ in range(n))


def filler(tag: str, lines: int, start: int = 0) -> str:
    """Texto deterministico de ~TOK_PER_LINE tokens por linha (o gerador do repro_tail.py)."""
    return "\n".join(
        f"Record {i:04d} of file {tag}: sensor {i * 7 % 97} read {i * 13 % 89}.{i % 10} volts at node alpha-{i % 31}, "
        f"operator noted drift {i * 3 % 17}." for i in range(start, start + lines))


def est_tokens(obj: Any) -> int:
    """Estimativa grosseira de tokens de uma lista de mensagens/texto (so para --dry-run e avisos)."""
    if isinstance(obj, str):
        return int(obj.count("\n") * TOK_PER_LINE + (len(obj.rsplit("\n", 1)[-1]) // 4) + 1)
    if isinstance(obj, list):
        return sum(est_tokens(m) for m in obj) + 8 * len(obj)
    if isinstance(obj, dict):
        n = est_tokens(obj.get("content") or "")
        for tc in obj.get("tool_calls") or []:
            n += est_tokens(json.dumps(tc.get("function", {})))
        return n
    return 0


def U(text: str) -> dict:
    return {"role": "user", "content": text}


def A(text: str) -> dict:
    return {"role": "assistant", "content": text}


def A_call(n: int, path: str = "a.txt") -> dict:
    """Mensagem do assistente com uma chamada de ferramenta (o fluxo real do opencode: assistant -> tool -> assistant)."""
    return {"role": "assistant", "content": "", "tool_calls": [{
        "id": f"call_{n:04d}", "type": "function",
        "function": {"name": "read", "arguments": json.dumps({"path": path})}}]}


def T(n: int, text: str) -> dict:
    return {"role": "tool", "tool_call_id": f"call_{n:04d}", "content": text}


def conv_hash(sid: str) -> int:
    """O `conv` que serve/server.py park_tag manda ao motor: FNV-1a de 64 bits do id da sessao, 63 bits, nunca 0."""
    h = 0xCBF29CE484222325
    for b in sid.strip().encode():
        h = ((h ^ b) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    h &= (1 << 63) - 1
    return h or 1


# ------------------------------------------------------------------------------------------------ log do motor

class LogTail:
    """Le o Inkling-2-Mini_UD-Q4_K_XL.log (acumula dias, alguns MB) SO a partir de um deslocamento: mark() antes, read_since() depois."""

    def __init__(self, path: str):
        self.path = path

    def mark(self) -> int:
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    def read_since(self, mark: int, partial: bool = False) -> list[str]:
        try:
            size = os.path.getsize(self.path)
            if size < mark:      # rodou/truncou: le tudo o que ha
                mark = 0
            if size == mark:
                return []
            with open(self.path, "rb") as f:
                f.seek(mark)
                data = f.read(size - mark)
        except OSError:
            return []
        text = data.decode("utf-8", "replace")
        lines = text.split("\n")
        if not partial and not text.endswith("\n"):
            lines = lines[:-1]       # linha ainda sendo escrita
        return [ln.rstrip("\r") for ln in lines if ln != ""]


PARK_RE = re.compile(r"\bpark: (?P<msg>.*)$")
_PARK_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("out_disk", re.compile(r"^out (\d+) positions \(rows from (\d+)\) to the disk in ([\d.]+) ms, ([\d.]+) MiB written")),
    ("out", re.compile(r"^out (\d+) positions \(rows from (\d+)\) in ([\d.]+) ms")),
    ("to_disk", re.compile(r"^a parked conversation of (\d+) positions to the disk: ([\d.]+) GiB written")),
    ("in", re.compile(r"^in (\d+) positions \((its end|its latest prompt)\)( from the disk)? in ([\d.]+) ms")),
    ("gave_up", re.compile(r"^gave up a parked (subagent's conversation|conversation) of (\d+) positions "
                           r"\((for the room|the least recently used)\)")),
    ("dropped_parked", re.compile(r"^dropped a parked conversation of (\d+) positions")),
    ("dropped_model", re.compile(r"^dropped the conversation in the model, (\d+) positions")),
    ("kept", re.compile(r"^kept the conversation in the model, (\d+) positions \(the request stays inside it: (-?\d+) new tokens\)")),
    ("no_room", re.compile(r"^no room for a conversation of (\d+) positions")),
    ("no_room_disk", re.compile(r"^no room on the disk for a conversation of (\d+) positions")),
    ("back_copy", re.compile(r"^back to the parked copy's point at (\d+)")),
    ("io_fail", re.compile(r"^a (write|read) (to|from) .* failed")),
    ("on", re.compile(r"^on - ")),
]
READING_RE = re.compile(r"reading the prompt: ([\d,]+) of ([\d,]+) tokens")
DONE_RE = re.compile(r"\bdone: (\d+) tokens in (\d+) s \(([\d.]+) tok/s\)(?: \((\w+), cancel=(True|False)\))?")


@dataclass
class ParkEv:
    kind: str
    nums: tuple
    raw: str

    @property
    def n(self) -> int:
        """Posicoes da conversa a que a linha se refere (o primeiro numero inteiro capturado)."""
        for x in self.nums:
            if isinstance(x, str) and x.isdigit():
                return int(x)
        return 0


def parse_park_line(line: str) -> ParkEv | None:
    m = PARK_RE.search(line)
    if not m:
        return None
    msg = m.group("msg").strip()
    for kind, rx in _PARK_PATTERNS:
        mm = rx.search(msg)
        if mm:
            return ParkEv(kind, mm.groups(), line.strip())
    return ParkEv("other", (), line.strip())


def park_events(lines: list[str]) -> list[ParkEv]:
    out = []
    for ln in lines:
        ev = parse_park_line(ln)
        if ev:
            out.append(ev)
    return out


def kinds(evs: list[ParkEv], *want: str) -> list[ParkEv]:
    return [e for e in evs if e.kind in want]


def reading_progress(lines: list[str]) -> list[tuple[int, int]]:
    """[(lidos, total)] das linhas `reading the prompt: X of Y tokens`."""
    out = []
    for ln in lines:
        m = READING_RE.search(ln)
        if m:
            out.append((int(m.group(1).replace(",", "")), int(m.group(2).replace(",", ""))))
    return out


def done_lines(lines: list[str]) -> list[dict]:
    out = []
    for ln in lines:
        m = DONE_RE.search(ln)
        if m:
            out.append({"tokens": int(m.group(1)), "secs": int(m.group(2)), "tok_s": float(m.group(3)),
                        "reason": m.group(4), "cancel": m.group(5) == "True", "raw": ln.strip()})
    return out


def fmt_done(lines: list[str]) -> str:
    d = done_lines(lines)
    return f"{d[-1]['tokens']} tokens, {d[-1]['reason']}, cancel={d[-1]['cancel']}" if d else "nenhum"


def relevant_lines(lines: list[str]) -> list[str]:
    """So o que interessa ao relatorio: park:, reading the prompt, done:."""
    return [ln.strip() for ln in lines if "park:" in ln or "reading the prompt" in ln or "done:" in ln]


def written_lines(lines: list[str]) -> list[str]:
    """Linhas que dizem que algo foi GRAVADO no disco (`... to the disk ... N MiB|GiB written`)."""
    return [ln.strip() for ln in lines if "park:" in ln and "written" in ln]


# ------------------------------------------------------------------------------------------------ orq.db

class DB:
    """Leitura (somente leitura) da tabela `requests` do orq.db."""

    COLS = ("id", "ts", "model", "aux", "stream", "status", "http_status", "queue_s", "ttft_s", "total_s",
            "prompt_tokens", "completion_tokens", "cache_read_tokens", "error")

    def __init__(self, path: str):
        self.path = path

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=5)
        c.row_factory = sqlite3.Row
        return c

    def rows_since(self, t0: float, model: str | None = None) -> list[dict]:
        sql = f"SELECT {', '.join(self.COLS)} FROM requests WHERE ts > ?"
        args: list = [t0]
        if model:
            sql += " AND model = ?"
            args.append(model)
        sql += " ORDER BY ts ASC, id ASC"
        try:
            c = self._conn()
            try:
                return [dict(r) for r in c.execute(sql, args)]
            finally:
                c.close()
        except sqlite3.Error:
            return []

    def last_ts(self) -> float | None:
        try:
            c = self._conn()
            try:
                r = c.execute("SELECT MAX(ts) FROM requests").fetchone()
                return float(r[0]) if r and r[0] is not None else None
            finally:
                c.close()
        except sqlite3.Error:
            return None

    def wait_row(self, t0: float, model: str | None, timeout: float = 15.0, statuses: tuple | None = None,
                 expect_prompt: int | None = None) -> dict | None:
        """A linha mais recente com ts > t0 (opcionalmente: status em `statuses`; de preferencia com o prompt esperado)."""
        end = time.time() + timeout
        while True:
            rows = self.rows_since(t0, model)
            if statuses:
                rows = [r for r in rows if r["status"] in statuses]
            if rows:
                if expect_prompt:
                    m = [r for r in rows if r.get("prompt_tokens") == expect_prompt]
                    if m:
                        return m[-1]
                return rows[-1]
            if time.time() >= end:
                return None
            time.sleep(0.2)


def pick_row(rows: list[dict], expect_prompt: int | None = None) -> dict | None:
    """Linha mais recente; se `expect_prompt`, a mais recente com esse prompt_tokens (desambigua pedidos alheios)."""
    if not rows:
        return None
    if expect_prompt:
        m = [r for r in rows if r.get("prompt_tokens") == expect_prompt]
        if m:
            return m[-1]
    return rows[-1]


# ------------------------------------------------------------------------------------------------ /park e /api/live

def http_get_json(url: str, timeout: float = 10.0, headers: dict | None = None) -> Any:
    _guard_live(url)
    u = urllib.parse.urlparse(url)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    try:
        conn.request("GET", (u.path or "/") + (f"?{u.query}" if u.query else ""), headers=headers or {})
        r = conn.getresponse()
        data = r.read()
        if r.status != 200:
            return None
        return json.loads(data)
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def park_engine(js: dict | None) -> dict | None:
    e = (js or {}).get("engine")
    return e if isinstance(e, dict) else None


def park_find(js: dict | None, conv: int | str) -> dict:
    """Onde esta a conversa `conv` segundo /park: {where: model|slot|None, slot, pos, disk, sub, wr_b, also_model}."""
    e = park_engine(js)
    out = {"where": None, "slot": None, "pos": 0, "disk": 0, "sub": 0, "wr_b": 0, "also_model": False, "slots": []}
    if not e:
        return out
    cv = str(conv)
    model = e.get("model") or {}
    in_model = str(model.get("conv")) == cv
    for s in e.get("slots") or []:
        if s.get("used") and str(s.get("conv")) == cv:
            out["slots"].append(s)
    if in_model:
        out.update(where="model", pos=int(model.get("pos") or 0), sub=int(model.get("sub") or 0),
                   slot=model.get("slot"))
        out["also_model"] = bool(out["slots"])
    if out["slots"]:
        s = max(out["slots"], key=lambda x: int(x.get("pos") or 0))
        if out["where"] is None:
            out.update(where="slot", slot=s.get("i"), pos=int(s.get("pos") or 0), sub=int(s.get("sub") or 0))
        out["disk"] = max(int(x.get("disk") or 0) for x in out["slots"])
        out["wr_b"] = max(int(x.get("wr_b") or 0) for x in out["slots"])
    return out


def park_free_slots(js: dict | None) -> int | None:
    e = park_engine(js)
    if not e:
        return None
    return sum(1 for s in (e.get("slots") or []) if not s.get("used"))


def park_brief(js: dict | None, names: dict[str, str] | None = None) -> str:
    """Uma linha compacta do /park para o relatorio: o modelo e os slots usados."""
    e = park_engine(js)
    if not e:
        return "/park: sem `engine` (IK2_PARK desligado, ainda sem pedido ou erro)"
    names = names or {}

    def nm(c) -> str:
        return names.get(str(c), "?" + str(c)[-4:]) if str(c) not in ("0", "None") else "-"

    m = e.get("model") or {}
    parts = [f"modelo={nm(m.get('conv'))}{'(sub)' if m.get('sub') else ''}@{m.get('pos')}"]
    for s in e.get("slots") or []:
        if s.get("used"):
            parts.append(f"[{s.get('i')}:{nm(s.get('conv'))}{'(sub)' if s.get('sub') else ''}@{s.get('pos')}"
                         f"{' disco' if s.get('disk') else ''} wr={int(s.get('wr_b') or 0) // 1048576}MiB]")
    t = e.get("tot") or {}
    parts.append(f"tot: ins={t.get('ins')} outs={t.get('outs')} drops={t.get('drops')} evicts={t.get('evicts')} "
                 f"noroom={t.get('noroom')} wr={int(t.get('wr_b') or 0) // 1048576}MiB")
    return " ".join(parts)


@dataclass
class IdleReport:
    ok: bool
    reasons: list[str]
    info: dict


def idle_report(live: dict | None, last_req_ts: float | None, now: float, model: str, quiet_s: float = 60.0) -> IdleReport:
    """Decide se o engine esta ocioso: /api/live status.inflight/waiting vazios, nenhum pedido concluido nos ultimos
    `quiet_s` segundos e o modelo carregado e pronto. Funcao pura (testada com dados sinteticos)."""
    reasons: list[str] = []
    info: dict = {}
    if live is None:
        reasons.append("nao consegui ler GET /api/live do orquestrador (fora do ar?)")
    else:
        st = live.get("status") or {}
        info["state"], info["current"] = st.get("state"), st.get("current")
        inflight = {k: v for k, v in (st.get("inflight") or {}).items() if v}
        waiting = st.get("waiting") or []
        if inflight:
            reasons.append(f"ha pedidos em voo: {inflight}")
        if waiting:
            reasons.append(f"ha {len(waiting)} pedido(s) na fila")
        if st.get("state") != "ready" or st.get("current") != model:
            reasons.append(f"o {model} nao esta carregado e pronto (state={st.get('state')}, current={st.get('current')})"
                           " - o primeiro pedido dispararia uma troca de modelo")
    if last_req_ts is not None:
        age = now - last_req_ts
        info["last_request_age_s"] = round(age, 1)
        if age < quiet_s:
            reasons.append(f"um pedido terminou ha {age:.0f} s (< {quiet_s:.0f} s): alguem esta usando o engine")
    return IdleReport(not reasons, reasons, info)


# ------------------------------------------------------------------------------------------------ cliente HTTP

@dataclass
class Cancel:
    """Como cancelar um stream: `prefill` (assim que o log mostrar `reading the prompt: X of Y` com X < Y) ou
    `generation` (depois de `min_chunks` pedacos de conteudo)."""
    kind: str = "generation"
    min_chunks: int = 12
    min_read: int = 1
    timeout_s: float = 120.0


@dataclass
class Result:
    label: str = ""
    sess: str = ""
    parent: str | None = None
    msgs: int = 0
    stream: bool = False
    t0: float = 0.0
    t1: float = 0.0
    http_status: int = 0
    headers: dict = field(default_factory=dict)
    text: str = ""
    signature: str = ""   # content + raciocinio + tool calls (com `tools` e reasoning none a resposta pode nao estar em `content`)
    has_tool_calls: bool = False
    finish: str | None = None
    usage: dict = field(default_factory=dict)
    row: dict | None = None
    cancelled: bool = False
    cancel_note: str = ""
    chunks: int = 0
    log: list[str] = field(default_factory=list)
    error: str = ""
    dry: bool = False
    first_byte_s: float | None = None
    park_after: dict | None = None
    mark: int = 0                      # deslocamento do Inkling-2-Mini.log no inicio do pedido

    @property
    def elapsed(self) -> float:
        return self.t1 - self.t0

    @property
    def prompt(self) -> int:
        if self.row and self.row.get("prompt_tokens"):
            return int(self.row["prompt_tokens"])
        if self.usage.get("prompt_tokens"):
            return int(self.usage["prompt_tokens"])
        prog = reading_progress(self.log)      # (pedido cancelado: sem usage; o total vem do `reading the prompt`)
        return prog[-1][1] if prog else 0

    @property
    def cache(self) -> int:
        if self.row and self.row.get("prompt_tokens") is not None:
            return int(self.row.get("cache_read_tokens") or 0)
        return int((self.usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)

    @property
    def cold(self) -> int:
        return max(0, self.prompt - self.cache)

    @property
    def total_s(self) -> float:
        if self.row and self.row.get("total_s") is not None:
            return float(self.row["total_s"])
        return self.elapsed

    @property
    def ttft_s(self) -> float | None:
        return self.row.get("ttft_s") if self.row else None

    @property
    def dup_dropped(self) -> bool:
        return self.headers.get("x-orq-dup-dropped") == "1"

    @property
    def events(self) -> list[ParkEv]:
        return park_events(self.log)

    def ok(self) -> bool:
        return self.http_status == 200 and not self.error


class RequestFailed(Exception):
    pass


def sse_events(lines: list[bytes]) -> list[dict]:
    """JSONs dos `data:` de um SSE (so para testes/depuracao)."""
    out = []
    for ln in lines:
        s = ln.decode("utf-8", "replace").strip()
        if s.startswith("data:") and s[5:].strip() not in ("", "[DONE]"):
            try:
                out.append(json.loads(s[5:].strip()))
            except ValueError:
                pass
    return out


class Client:
    def __init__(self, env: Env):
        self.env = env
        self.db = DB(env.db_path)
        self.log = LogTail(env.log_path)

    # -- headers/body
    def _headers(self, sess: str, parent: str | None, extra: dict | None) -> dict:
        h = {"Content-Type": "application/json", "x-opencode-session-id": sess}
        if self.env.api_key:
            h["Authorization"] = f"Bearer {self.env.api_key}"
        if parent:
            h["x-opencode-parent-session-id"] = parent
        h.update(extra or {})
        return h

    def _body(self, msgs: list, *, stream: bool, max_tokens: int | None, temperature: float | None,
              tools: bool, reasoning: str | None, extra: dict | None) -> dict:
        b: dict = {"model": self.env.model, "messages": msgs, "stream": stream}
        if reasoning:
            b["reasoning_effort"] = reasoning
        if tools:
            b["tools"] = TOOLS
        if max_tokens is not None:
            b["max_tokens"] = max_tokens
        if temperature is not None:
            b["temperature"] = temperature
        if stream:
            b["stream_options"] = {"include_usage": True}
        b.update(extra or {})
        return b

    # -- o pedido
    def ask(self, label: str, sess: str, msgs: list, *, parent: str | None = None, stream: bool = False,
            max_tokens: int | None = 8, temperature: float | None = None, tools: bool = True,
            cancel: Cancel | None = None, headers: dict | None = None, body: dict | None = None,
            base_url: str | None = None, reasoning: str | None = "none", use_db: bool = True,
            expect_row: bool = True, settle: bool = True) -> Result:
        base_url = base_url or self.env.orq_url
        _guard_live(base_url)
        u = urllib.parse.urlparse(base_url)
        r = Result(label=label, sess=sess, parent=parent, msgs=len(msgs), stream=stream)
        payload = json.dumps(self._body(msgs, stream=stream, max_tokens=max_tokens, temperature=temperature,
                                        tools=tools, reasoning=reasoning, extra=body)).encode()
        mark = self.log.mark()
        r.mark = mark
        r.t0 = time.time()
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=self.env.timeout_s)
        try:
            conn.request("POST", "/v1/chat/completions", payload, self._headers(sess, parent, headers))
            sock = conn.sock   # (guardado: com `Connection: close` o http.client larga conn.sock apos getresponse())
            if stream:
                self._read_stream(conn, sock, r, cancel, mark)
            else:
                resp = conn.getresponse()
                self._fill_headers(r, resp)
                data = resp.read()
                r.first_byte_s = time.time() - r.t0
                if resp.status != 200:
                    r.error = f"HTTP {resp.status}: {data[:300].decode('utf-8', 'replace')}"
                else:
                    d = json.loads(data)
                    ch = (d.get("choices") or [{}])[0]
                    msg = ch.get("message") or {}
                    r.text = (msg.get("content") or "")
                    r.signature = "%s|%s|%s" % (msg.get("content") or "", msg.get("reasoning_content") or "",
                                               json.dumps(msg.get("tool_calls") or [], sort_keys=True))
                    r.has_tool_calls = bool(msg.get("tool_calls"))
                    r.finish = ch.get("finish_reason")
                    r.usage = d.get("usage") or {}
        except (OSError, http.client.HTTPException, ValueError) as e:
            r.error = f"{type(e).__name__}: {e}"
        finally:
            try:
                conn.close()
            except OSError:
                pass
        r.t1 = time.time()
        # medidas: DB (a linha e gravada antes da resposta nao-stream; no stream, depois do fim) e log do motor
        if use_db and expect_row and (not r.error or r.cancelled):
            statuses = ("client_gone", "cancelled", "error", "ok") if r.cancelled else None
            r.row = self.db.wait_row(r.t0, self.env.model, timeout=20.0, statuses=statuses,
                                     expect_prompt=int(r.usage.get("prompt_tokens") or 0) or None)
        if settle:   # (cancelado: o motor so ve o cancelamento no proximo ponto de parada; espera o `done:` dele)
            r.log = self.settle_log(mark, want_done=not r.dup_dropped and (not r.error or r.cancelled),
                                    timeout=150.0 if r.cancelled else 8.0)
        else:
            r.log = self.log.read_since(mark)
        return r

    @staticmethod
    def _fill_headers(r: Result, resp) -> None:
        r.http_status = resp.status
        r.headers = {k.lower(): v for k, v in resp.getheaders()}

    def _read_stream(self, conn: http.client.HTTPConnection, sock: socket.socket | None, r: Result,
                     cancel: Cancel | None, mark: int) -> None:
        resp = conn.getresponse()
        self._fill_headers(r, resp)
        if resp.status != 200:
            r.error = f"HTTP {resp.status}: {resp.read()[:300].decode('utf-8', 'replace')}"
            return
        q: queue.Queue = queue.Queue()

        def reader():
            try:
                while True:
                    ln = resp.readline()
                    if not ln:
                        break
                    q.put(ln)
            except Exception as e:   # noqa: BLE001 - a conexao pode ser fechada pelo cancelamento
                q.put(e)
            finally:
                q.put(None)

        threading.Thread(target=reader, daemon=True).start()
        text: list[str] = []
        sig_parts: list[str] = []
        deadline = time.time() + self.env.timeout_s
        t_cancel_limit = time.time() + (cancel.timeout_s if cancel else 0)
        while True:
            try:
                item = q.get(timeout=0.2)
            except queue.Empty:
                if cancel and cancel.kind == "prefill":
                    prog = [p for p in reading_progress(self.log.read_since(mark)) if p[0] < p[1]]
                    if prog and prog[-1][0] >= cancel.min_read:
                        self._do_cancel(conn, sock, r, f"no prefill ({prog[-1][0]} de {prog[-1][1]} tokens lidos)")
                        break
                    if time.time() > t_cancel_limit:
                        self._do_cancel(conn, sock, r, "por tempo, SEM ver `reading the prompt` com X < Y (cancelamento fora do prefill?)")
                        break
                if time.time() > deadline:
                    r.error = "timeout lendo o stream"
                    break
                continue
            if item is None:
                break
            if isinstance(item, Exception):
                if not r.cancelled:
                    r.error = f"{type(item).__name__}: {item}"
                break
            s = item.decode("utf-8", "replace").strip()
            if not s.startswith("data:"):
                continue
            body = s[5:].strip()
            if body == "[DONE]":
                break
            try:
                d = json.loads(body)
            except ValueError:
                continue
            if d.get("error"):
                r.error = f"erro no stream: {json.dumps(d['error'])[:300]}"
                break
            if isinstance(d.get("usage"), dict):
                r.usage = d["usage"]
            for ch in d.get("choices") or []:
                delta = ch.get("delta") or {}
                sig_parts.append((delta.get("content") or "") + "\x00" + (delta.get("reasoning_content") or "")
                                 + "\x00" + json.dumps(delta.get("tool_calls") or [], sort_keys=True))
                if delta.get("content"):
                    text.append(delta["content"])
                    r.chunks += 1
                    if r.first_byte_s is None:
                        r.first_byte_s = time.time() - r.t0
                if delta.get("reasoning_content") or delta.get("tool_calls"):
                    r.chunks += 1
                    if delta.get("tool_calls"):
                        r.has_tool_calls = True
                    if r.first_byte_s is None:
                        r.first_byte_s = time.time() - r.t0
                if ch.get("finish_reason"):
                    r.finish = ch["finish_reason"]
            if cancel and cancel.kind == "generation" and r.chunks >= cancel.min_chunks:
                self._do_cancel(conn, sock, r, f"na geracao (apos {r.chunks} pedacos de saida)")
                break
            if cancel and cancel.kind == "prefill" and r.chunks > 0 and not r.cancelled:
                self._do_cancel(conn, sock, r, "TARDE: o prefill ja tinha acabado (saida ja comecou)")
                break
        r.text = "".join(text)
        r.signature = "".join(sig_parts)

    @staticmethod
    def _do_cancel(conn: http.client.HTTPConnection, sock: socket.socket | None, r: Result, note: str) -> None:
        """Fecha a conexao no meio do stream (o que o opencode faz no ESC): FIN imediato, sem ler o resto."""
        r.cancelled, r.cancel_note = True, note
        for s in (sock, conn.sock):
            try:
                if s is not None:
                    s.shutdown(socket.SHUT_RDWR)
                    s.close()
            except OSError:
                pass
        try:
            conn.close()
        except OSError:
            pass

    def settle_log(self, mark: int, want_done: bool, timeout: float = 8.0) -> list[str]:
        """Espera (ate `timeout`) a linha `done:` do pedido aparecer no log (o wrapper escreve com um pouco de atraso)."""
        end = time.time() + timeout
        while True:
            lines = self.log.read_since(mark)
            if not want_done or done_lines(lines) or time.time() >= end:
                return lines
            time.sleep(0.2)

    def wait_done(self, mark: int, timeout: float = 90.0) -> list[str]:
        """Depois de um cancelamento: espera o `done: ... cancel=True` do motor antes do proximo pedido."""
        return self.settle_log(mark, True, timeout)

    def park(self) -> dict | None:
        return http_get_json(self.env.engine_url.rstrip("/") + "/park", timeout=5.0)

    def live(self) -> dict | None:
        h = {"Authorization": f"Bearer {self.env.api_key}"} if self.env.api_key else {}
        return http_get_json(self.env.orq_url.rstrip("/") + "/api/live", timeout=10.0, headers=h)


# ------------------------------------------------------------------------------------------------ eventos do orquestrador

def events_since(path: str, mark: int, name: str | None = None) -> list[dict]:
    """Eventos do events.jsonl (linhas JSON) gravados depois de `mark` (deslocamento em bytes), opcionalmente de um tipo."""
    out = []
    for ln in LogTail(path).read_since(mark):
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if name is None or d.get("event") == name:
            out.append(d)
    return out


# ------------------------------------------------------------------------------------------------ resultados

@dataclass
class Check:
    name: str
    expected: str
    measured: str
    ok: bool | None          # None: so no --dry-run
    grave: bool = False      # FAIL grave (ex.: corrupcao silenciosa)


@dataclass
class Step:
    label: str
    sess: str
    msgs: int
    prompt: int
    cache: int
    cold: int
    total_s: float
    ttft_s: float | None
    status: str
    stream: bool
    log: list[str]
    park: str
    note: str = ""


@dataclass
class ScenarioResult:
    num: int
    name: str
    status: str = "?"           # PASS | FAIL | ERROR | SKIP | DRY
    checks: list[Check] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str = ""
    secs: float = 0.0

    def to_json(self) -> dict:
        return {"num": self.num, "name": self.name, "status": self.status, "secs": round(self.secs, 1),
                "error": self.error, "notes": self.notes,
                "checks": [c.__dict__ for c in self.checks],
                "steps": [s.__dict__ for s in self.steps]}


_ALL_NAMES: dict[str, tuple[int, str]] = {}      # conv (decimal) -> (cenario, nome curto), de toda a execucao


class Ctx:
    """O que um cenario ve: sessoes/rotulos unicos, ask(), checagens e anotacoes. Com dry=True nada e enviado."""

    def __init__(self, env: Env, args: Any, client: Client | None, num: int, name: str, run_id: str, dry: bool = False,
                 out: Callable[[str], None] = print):
        self.env, self.args, self.client = env, args, client
        self.num, self.name, self.run_id, self.dry, self.out = num, name, run_id, dry, out
        self.res = ScenarioResult(num, name)
        self.names: dict[str, str] = {}            # conv (decimal) -> nome curto
        self._k = 0
        self.lines: int = int(getattr(args, "lines", 170))

    # -- identificadores
    def sess(self, short: str) -> str:
        """`ses_lc<run>_s<num>_<short>` (<= 40 caracteres: e o que /park mostra em `sid`)."""
        s = f"ses_lc{self.run_id}_s{self.num:02d}_{short}"[:40]
        self.names[str(conv_hash(s))] = short
        _ALL_NAMES[str(conv_hash(s))] = (self.num, short)
        return s

    def name_map(self) -> dict[str, str]:
        """conv -> nome para o relatorio: curto nas sessoes deste cenario, `sNN:nome` nas sobras de outros."""
        return {c: (n if num == self.num else f"s{num}:{n}") for c, (num, n) in _ALL_NAMES.items()}

    def tag(self) -> str:
        self._k += 1
        return new_tag()

    def conv(self, sess: str) -> int:
        return conv_hash(sess)

    # -- texto
    def big(self, lines: int | None = None, tag: str | None = None) -> str:
        return filler(tag or self.tag(), self.lines if lines is None else lines)

    # -- pedidos
    def ask(self, label: str, sess: str, msgs: list, **kw: Any) -> Result:
        if self.dry:
            r = self._fake(label, sess, msgs, **kw)
        else:
            self.pause_guard()
            r = self.client.ask(label, sess, msgs, **kw)
            r.park_after = self.client.park() if not kw.get("base_url") else None
        self._record(r, kw)
        return r

    def pause_guard(self) -> None:
        """Mantem >= env.min_gap_s (1 s) entre pedidos da mesma execucao (o dup_guard descarta N-1 em < 250 ms)."""
        gap = time.time() - getattr(self, "_last_end", 0.0)
        if gap < self.env.min_gap_s:
            time.sleep(self.env.min_gap_s - gap)

    def _fake(self, label: str, sess: str, msgs: list, **kw: Any) -> Result:
        r = Result(label=label, sess=sess, parent=kw.get("parent"), msgs=len(msgs), stream=bool(kw.get("stream")))
        r.dry, r.http_status = True, 200
        r.usage = {"prompt_tokens": est_tokens(msgs), "completion_tokens": 8,
                   "prompt_tokens_details": {"cached_tokens": est_tokens(msgs)}}
        r.text, r.finish = "OK", "length"
        r.t0 = r.t1 = time.time()
        return r

    def record(self, r: Result, kw: dict | None = None) -> Result:
        """Registra um Result obtido fora de ask() (ex.: pedidos concorrentes do cenario 13)."""
        self._record(r, kw or {})
        return r

    def _record(self, r: Result, kw: dict) -> None:
        self._last_end = time.time()
        brief = park_brief(r.park_after, self.name_map()) if not r.dry else ""
        status = (r.row or {}).get("status") or ("dry" if r.dry else ("erro" if r.error else "?"))
        if r.cancelled:
            status = "cancelado"
        if r.dup_dropped:
            status = "dup-descartado"
        st = Step(r.label, self.names.get(str(conv_hash(r.sess)), r.sess), r.msgs, r.prompt, r.cache, r.cold,
                  round(r.total_s, 2), (round(r.ttft_s, 2) if r.ttft_s is not None else None), status, r.stream,
                  relevant_lines(r.log), brief, r.cancel_note)
        self.res.steps.append(st)
        extra = []
        if kw.get("parent"):
            extra.append("sub")
        if r.stream:
            extra.append("stream")
        if kw.get("cancel"):
            extra.append(f"cancel:{kw['cancel'].kind}")
        what = f"prompt~{r.prompt}" if r.dry else (f"prompt={r.prompt} cache={r.cache} frio={r.cold} total={r.total_s:.1f}s")
        evs = "; ".join(f"{e.kind}:{e.n}" for e in r.events) if not r.dry else ""
        self.out(f"    {r.label:<34} sess={st.sess:<6} msgs={r.msgs:<3} {what} [{status}]"
                 f"{' (' + ','.join(extra) + ')' if extra else ''}{'  ' + evs if evs else ''}")
        if r.error:
            self.out(f"      ERRO: {r.error}")
        if r.cancelled:
            self.out(f"      cancelado {r.cancel_note}")

    def must(self, r: Result) -> Result:
        """Aborta o cenario (ERROR) se o pedido falhou (HTTP != 200 etc.)."""
        if not r.dry and not r.ok():
            raise RequestFailed(f"{r.label}: {r.error or 'HTTP ' + str(r.http_status)}")
        return r

    def answer(self, r: Result, default: str = "OK") -> str:
        """Texto da resposta para virar a mensagem do assistente no historico (cai em `default` se vazia)."""
        t = (r.text or "").strip()
        return t if t else default

    # -- checagens
    def check(self, name: str, expected: str, measured: str, ok: bool, grave: bool = False) -> bool:
        c = Check(name, expected, "-" if self.dry else measured, None if self.dry else bool(ok), grave)
        self.res.checks.append(c)
        mark = "DRY " if self.dry else ("ok  " if ok else "FAIL")
        self.out(f"    [{mark}] {name}: esperado {expected}" + ("" if self.dry else f" | medido {measured}"))
        return bool(ok)

    def check_cache(self, name: str, r: Result, ref_prompt: int, frac: float, what: str = "prompt de referencia") -> bool:
        need = int(frac * ref_prompt)
        ok = r.cache >= need
        pct = (100.0 * r.cache / ref_prompt) if ref_prompt else 0.0
        return self.check(name, f"cache_read >= {frac:.0%} do {what} ({ref_prompt}) = {need}",
                          f"cache_read={r.cache} ({pct:.1f}%) frio={r.cold}", ok)

    def check_cold(self, name: str, r: Result, max_cold: int, what: str) -> bool:
        """Custo maximo de releitura (tokens frios): para os casos em que so ha ponto de retorno nos marcos de 2048 tokens."""
        ok = r.cold <= max_cold
        return self.check(name, f"frio <= {max_cold} tokens ({what})", f"cache_read={r.cache} frio={r.cold} de {r.prompt}", ok)

    def check_log(self, name: str, lines: list[str], kind: str, present: bool, expected_text: str | None = None) -> bool:
        evs = kinds(park_events(lines), kind)
        ok = (len(evs) > 0) == present
        what = expected_text or f"`{kind}` {'presente' if present else 'ausente'} no log do motor"
        return self.check(name, what, f"{len(evs)} linha(s): " + ("; ".join(e.raw[-90:] for e in evs[:2]) if evs else "nenhuma"), ok)

    def note(self, text: str, static: bool = False) -> None:
        """Anotacao do relatorio. No --dry-run so as `static` (as demais descrevem medidas que nao existem)."""
        if self.dry and not static:
            return
        self.res.notes.append(text)
        self.out(f"    nota: {text}")

    def park(self) -> dict | None:
        return None if self.dry else self.client.park()

    def sleep(self, s: float) -> None:
        if not self.dry:
            time.sleep(s)


# ------------------------------------------------------------------------------------------------ execucao e relatorio

def run_scenario(num: int, name: str, fn: Callable[[Ctx], None], ctx: Ctx) -> ScenarioResult:
    t0 = time.time()
    try:
        fn(ctx)
        if ctx.dry:
            ctx.res.status = "DRY"
        elif not ctx.res.checks:
            ctx.res.status = "ERROR"
            ctx.res.error = "o cenario nao registrou nenhuma checagem"
        else:
            ctx.res.status = "PASS" if all(c.ok for c in ctx.res.checks) else "FAIL"
    except SkipScenario as e:
        ctx.res.status, ctx.res.error = "SKIP", str(e)
    except KeyboardInterrupt:
        ctx.res.status, ctx.res.error = "ERROR", "interrompido (Ctrl-C)"
        ctx.res.secs = time.time() - t0
        raise
    except Exception as e:   # noqa: BLE001
        ctx.res.status = "ERROR"
        ctx.res.error = f"{type(e).__name__}: {e}"
        ctx.out("    " + traceback.format_exc().strip().replace("\n", "\n    "))
    ctx.res.secs = time.time() - t0
    return ctx.res


class SkipScenario(Exception):
    pass


def _cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 3] + "..."


def _wrap(s: str, w: int) -> list[str]:
    import textwrap
    return textwrap.wrap(str(s), w, break_long_words=True, break_on_hyphens=False) or [""]


def format_table(results: list[ScenarioResult]) -> str:
    """Tabela final: cenario | checagem | esperado | medido | PASS/FAIL (uma linha por checagem, celulas quebradas)."""
    cols = [("#", 2), ("cenario", 20), ("checagem", 26), ("esperado", 34), ("medido", 34), ("resultado", 10)]
    sep = " | "
    head = sep.join(f"{n:<{w}}" for n, w in cols)
    out = [head, "-" * len(head)]
    for r in results:
        rows: list[list[str]] = []
        if r.status in ("SKIP", "ERROR") or not r.checks:
            rows.append([str(r.num), r.name, "-", "-", r.error or "-", r.status])
        else:
            for i, c in enumerate(r.checks):
                res = "DRY" if c.ok is None else ("PASS" if c.ok else ("FAIL GRAVE" if c.grave else "FAIL"))
                rows.append([str(r.num) if i == 0 else "", r.name if i == 0 else "", c.name, c.expected, c.measured, res])
        for row in rows:
            cells = [_wrap(v, w) for v, (_, w) in zip(row, cols)]
            for k in range(max(len(c) for c in cells)):
                out.append(sep.join(f"{(c[k] if k < len(c) else ''):<{w}}" for c, (_, w) in zip(cells, cols)).rstrip())
        out.append("-" * len(head))
    return "\n".join(out)


def failure_detail(r: ScenarioResult, max_lines: int = 60) -> str:
    """Para cada cenario que falhou: passos, trechos do log do motor (park:/reading/done:) e a tabela do park."""
    out = [f"=== {r.num} {r.name}: {r.status} ==="]
    if r.error:
        out.append(f"erro: {r.error}")
    for c in r.checks:
        if c.ok is False:
            out.append(f"FALHOU: {c.name}\n   esperado: {c.expected}\n   medido:   {c.measured}")
    for n in r.notes:
        out.append(f"nota: {n}")
    shown = 0
    for s in r.steps:
        out.append(f"-- {s.label} [{s.sess}] prompt={s.prompt} cache={s.cache} frio={s.cold} total={s.total_s}s ({s.status})"
                   + (f" {s.note}" if s.note else ""))
        reading = [ln for ln in s.log if "reading the prompt" in ln]
        skip = set(reading[1:-1])               # (as linhas de progresso da leitura: so a primeira e a ultima)
        if skip:
            out.append(f"     ({len(skip)} linhas intermediarias de `reading the prompt` omitidas)")
        for ln in s.log:
            if ln in skip:
                continue
            if shown >= max_lines:
                break
            out.append("     log: " + _cut(ln, 170))
            shown += 1
        if s.park:
            out.append("     park: " + _cut(s.park, 200))
    return "\n".join(out)
