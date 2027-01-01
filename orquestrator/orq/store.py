"""Store SQLite (WAL) da telemetria e do ledger de consultas.

O mesmo arquivo `orq.db` e usado pelo agendador, pela ponte MCP e pelo dashboard.
Escritas sao pequenas e serializadas por um lock; o dashboard le pela mesma conexao
no processo do agendador. Outro processo pode abrir com `readonly=True`.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from bisect import bisect_left
from collections import defaultdict
from pathlib import Path
from typing import Any, TYPE_CHECKING

from .telemetry import pct

if TYPE_CHECKING:                       # evita import circular em runtime
    from .telemetry import RequestTrace


SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    model TEXT NOT NULL,
    aux INTEGER NOT NULL DEFAULT 0,
    stream INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',
    http_status INTEGER,
    queue_s REAL,
    ttft_s REAL,
    total_s REAL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    prefill_tps REAL,
    decode_tps REAL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_ts ON requests(ts);
CREATE INDEX IF NOT EXISTS idx_requests_model_ts ON requests(model, ts);

CREATE TABLE IF NOT EXISTS swaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    from_model TEXT,
    to_model TEXT NOT NULL,
    reason TEXT,
    stop_s REAL,
    gpu_wait_s REAL,
    start_s REAL,
    ok INTEGER NOT NULL DEFAULT 1,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_swaps_ts ON swaps(ts);

CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    gpu_index INTEGER NOT NULL,
    gpu_name TEXT,
    vram_used_mib INTEGER,
    vram_total_mib INTEGER,
    util_pct REAL,
    temp_c REAL,
    power_w REAL,
    ram_used_mib INTEGER,
    ram_total_mib INTEGER
);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);

CREATE TABLE IF NOT EXISTS timeline (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    model TEXT,
    state TEXT NOT NULL,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_timeline_ts ON timeline(ts);

CREATE TABLE IF NOT EXISTS energy_meta (
    k TEXT PRIMARY KEY,
    v REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS energy_hourly (
    hour REAL NOT NULL,
    model TEXT NOT NULL,
    wh_active REAL NOT NULL DEFAULT 0,      -- GPU enquanto havia pedido desse modelo na placa
    wh_loaded REAL NOT NULL DEFAULT 0,      -- GPU enquanto o modelo estava carregado
    wh_pre REAL NOT NULL DEFAULT 0,         -- prefill dos pedidos validos (energia e tempo efetivo)
    wh_dec REAL NOT NULL DEFAULT 0,
    s_pre REAL NOT NULL DEFAULT 0,
    s_dec REAL NOT NULL DEFAULT 0,
    n INTEGER NOT NULL DEFAULT 0,           -- pedidos validos que terminaram na hora
    new_tokens INTEGER NOT NULL DEFAULT 0,
    out_tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, model)
);

CREATE TABLE IF NOT EXISTS cache_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    model TEXT,
    slot_id INTEGER,
    n_ctx INTEGER,
    n_prompt_tokens INTEGER,
    n_prompt_tokens_processed INTEGER,
    n_prompt_tokens_cache INTEGER,
    n_decoded INTEGER,
    n_remain INTEGER,
    is_processing INTEGER
);
CREATE INDEX IF NOT EXISTS idx_cache_samples_ts ON cache_samples(ts);

CREATE TABLE IF NOT EXISTS consults (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    consultant TEXT NOT NULL,
    harness TEXT,
    model TEXT,
    effort TEXT,
    cwd TEXT,
    session_id TEXT,
    herdr_name TEXT,
    pane_id TEXT,
    workspace_id TEXT,
    tab_id TEXT,
    status TEXT NOT NULL,
    started_ts REAL,
    ended_ts REAL,
    duration_s REAL,
    ttft_s REAL,
    turns INTEGER NOT NULL DEFAULT 1,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    cost_usd REAL,
    error TEXT,
    transcript_path TEXT,
    prompt_path TEXT,
    answer_path TEXT,
    meta_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_consults_started ON consults(started_ts);
CREATE INDEX IF NOT EXISTS idx_consults_status ON consults(status);

CREATE TABLE IF NOT EXISTS consultants_state (
    kind TEXT NOT NULL,
    consultant TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    updated_ts REAL NOT NULL,
    PRIMARY KEY (kind, consultant)
);

CREATE TABLE IF NOT EXISTS chat_sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT 'Novo chat',
    model TEXT,
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_updated ON chat_sessions(updated_ts DESC);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    model TEXT,
    ts REAL NOT NULL,
    reasoning TEXT,
    tool_calls TEXT,
    tokens_json TEXT,
    error TEXT,
    FOREIGN KEY(chat_id) REFERENCES chat_sessions(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_chat_ts ON chat_messages(chat_id, ts, id);

CREATE TABLE IF NOT EXISTS persistent_runs (
    run_id TEXT PRIMARY KEY,
    session_hash TEXT NOT NULL,
    provider TEXT,
    model TEXT,
    agent TEXT,
    objective TEXT,
    state TEXT NOT NULL,
    reason TEXT,
    duration_s REAL,
    started_ts REAL NOT NULL,
    deadline_ts REAL,
    ended_ts REAL,
    updated_ts REAL NOT NULL,
    steps INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    wrapup INTEGER NOT NULL DEFAULT 0,
    notes_json TEXT,
    results_json TEXT,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_persistent_updated ON persistent_runs(updated_ts DESC);
CREATE INDEX IF NOT EXISTS idx_persistent_state ON persistent_runs(state, updated_ts DESC);
"""

DEFAULT_CHAT_TITLE = "Novo chat"
CHAT_ROLES = ("user", "assistant", "system")
_CHAT_SELECT = """SELECT s.id, s.title, s.model, s.created_ts, s.updated_ts,
       (SELECT COUNT(*) FROM chat_messages m WHERE m.chat_id = s.id) AS message_count
FROM chat_sessions s"""


def chat_title(text: str, limit: int = 60) -> str:
    """Titulo curto e de uma linha a partir da primeira mensagem do usuario."""
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def _chat_message(row: sqlite3.Row) -> dict:
    msg = dict(row)
    try:
        msg["tool_calls"] = json.loads(msg["tool_calls"]) if msg.get("tool_calls") else []
    except (TypeError, ValueError):
        msg["tool_calls"] = []
    try:
        msg["tokens"] = json.loads(msg["tokens_json"]) if msg.get("tokens_json") else None
    except (TypeError, ValueError):
        msg["tokens"] = None
    msg.pop("tokens_json", None)
    return msg

CONSULT_COLS = {
    "id", "kind", "consultant", "harness", "model", "effort", "cwd", "session_id",
    "herdr_name", "pane_id", "workspace_id", "tab_id", "status", "started_ts",
    "ended_ts", "duration_s", "ttft_s", "turns", "prompt_tokens",
    "completion_tokens", "cache_read_tokens", "cache_write_tokens", "cost_usd",
    "error", "transcript_path", "prompt_path", "answer_path", "meta_json",
}


PERSISTENT_COLS = {
    "run_id", "session_hash", "provider", "model", "agent", "objective", "state",
    "reason", "duration_s", "started_ts", "deadline_ts", "ended_ts", "updated_ts",
    "steps", "attempts", "wrapup", "notes_json", "results_json", "last_error",
}


def _persistent_row(row: sqlite3.Row) -> dict:
    out = dict(row)
    for key, col in (("notes", "notes_json"), ("results", "results_json")):
        raw = out.pop(col, None)
        try:
            value = json.loads(raw) if raw else []
        except (TypeError, ValueError):
            value = []
        out[key] = value if isinstance(value, list) else []
    out["wrapup"] = bool(out.get("wrapup"))
    return out


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _dig(obj, *keys):
    cur = obj
    for key in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


class Store:
    def __init__(self, path: str | Path, readonly: bool = False):
        self.path = Path(path).expanduser()
        self.readonly = readonly
        self._lock = threading.RLock()
        self._idx_cache: tuple | None = None       # (instante, primeira amostra, energy) de _live_index
        if readonly:
            uri = f"file:{self.path}?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=5)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=5)
            with self._lock:
                self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.execute("PRAGMA synchronous=NORMAL")
                self.conn.execute("PRAGMA busy_timeout=5000")
                self.conn.execute("PRAGMA foreign_keys=ON")
                self.conn.executescript(SCHEMA)
                self.conn.commit()
        self.conn.row_factory = sqlite3.Row

    # ------------------------------------------------------------- primitivas
    def _all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def _one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    def _write(self, sql: str, params: tuple = ()):
        with self._lock:
            with self.conn:
                self.conn.execute(sql, params)

    def close(self):
        with self._lock:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass

    # ------------------------------------------------------------- requests
    def record_request(self, trace: "RequestTrace"):
        usage = trace.usage or {}
        timings = trace.timings or {}
        t_end = trace.t_end if trace.t_end is not None else time.monotonic()
        t_grant = trace.t_grant
        queue_s = (t_grant - trace.t_enqueue) if t_grant is not None else max(0.0, t_end - trace.t_enqueue)
        ttft_s = (trace.t_first_token - t_grant) if (
            trace.t_first_token is not None and t_grant is not None) else None
        total_s = max(0.0, t_end - trace.t_enqueue)

        prompt = _int(usage.get("prompt_tokens")) or _int(timings.get("prompt_n"))
        completion = _int(usage.get("completion_tokens")) or _int(timings.get("predicted_n"))
        cache_read = (_int(usage.get("cache_read_input_tokens"))
                      or _int(_dig(usage, "prompt_tokens_details", "cached_tokens"))
                      or _int(timings.get("cache_n")))
        cache_write = (_int(usage.get("cache_creation_input_tokens"))
                       or _int(_dig(usage, "prompt_tokens_details", "cache_creation_tokens")))
        prefill = _float(timings.get("prompt_per_second"))
        decode = _float(timings.get("predicted_per_second"))
        if prefill is None and prompt and ttft_s and ttft_s > 0:
            prefill = prompt / ttft_s
        if decode is None and completion and total_s and ttft_s is not None and total_s > ttft_s:
            decode = completion / (total_s - ttft_s)

        status = trace.status or "ok"
        error = trace.error
        if trace.http_status and trace.http_status >= 400 and status == "ok":
            status = "error"
            error = error or f"HTTP {trace.http_status}"

        self._write(
            """INSERT INTO requests
               (ts, model, aux, stream, status, http_status, queue_s, ttft_s, total_s,
                prompt_tokens, completion_tokens, cache_read_tokens, cache_write_tokens,
                prefill_tps, decode_tps, error)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (time.time(), trace.model, int(trace.aux), int(trace.stream), status,
             trace.http_status, queue_s, ttft_s, total_s, prompt, completion,
             cache_read, cache_write, prefill, decode, error))

    def recent_requests(self, limit: int = 20) -> list[dict]:
        rows = self._all("SELECT * FROM requests ORDER BY ts DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def hourly_usage(self, since: float) -> list[dict]:
        """Tokens por dia/hora local e por modelo, desde `since` (mapa de calor do dashboard)."""
        rows = self._all(
            "SELECT strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') AS day,"
            " CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INTEGER) AS hour,"
            " model, COUNT(*) AS requests,"
            " COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,"
            " COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,"
            " COALESCE(SUM(completion_tokens), 0) AS completion_tokens"
            " FROM requests WHERE ts >= ? GROUP BY day, hour, model ORDER BY day, hour", (since,))
        return [dict(r) for r in rows]

    # ------------------------------------------------------------- swaps/timeline
    def record_swap(self, from_model: str | None, to_model: str, reason: str = "",
                    stop_s: float | None = None, gpu_wait_s: float | None = None,
                    start_s: float | None = None, ok: bool = True,
                    error: str | None = None, ts: float | None = None):
        self._write(
            """INSERT INTO swaps
               (ts, from_model, to_model, reason, stop_s, gpu_wait_s, start_s, ok, error)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (ts if ts is not None else time.time(), from_model, to_model, reason,
             stop_s, gpu_wait_s, start_s, int(ok), error))

    def record_timeline(self, model: str | None, state: str, reason: str = "",
                        ts: float | None = None):
        self._write("INSERT INTO timeline (ts, model, state, reason) VALUES (?,?,?,?)",
                    (ts if ts is not None else time.time(), model, state, reason))

    def timeline_since(self, since: float, limit: int | None = None) -> list[dict]:
        if limit:
            # as N mais recentes dentro da janela, devolvidas em ordem cronologica
            sql = ("SELECT ts, model, state, reason FROM ("
                   "  SELECT ts, model, state, reason FROM timeline WHERE ts >= ? "
                   "  ORDER BY ts DESC LIMIT ?) ORDER BY ts")
            params: tuple = (since, limit)
        else:
            sql = "SELECT ts, model, state, reason FROM timeline WHERE ts >= ? ORDER BY ts"
            params = (since,)
        return [dict(r) for r in self._all(sql, params)]

    # ------------------------------------------------------------- samples
    def record_samples(self, ts: float, gpus: list[dict], ram):
        ram_used = int(getattr(ram, "used", 0) / (1024 * 1024))
        ram_total = int(getattr(ram, "total", 0) / (1024 * 1024))
        rows = []
        if gpus:
            for g in gpus:
                rows.append((ts, g.get("gpu_index", 0), g.get("gpu_name"),
                             g.get("vram_used_mib"), g.get("vram_total_mib"),
                             g.get("util_pct"), g.get("temp_c"), g.get("power_w"),
                             ram_used, ram_total))
        else:
            rows.append((ts, -1, None, None, None, None, None, None, ram_used, ram_total))
        with self._lock:
            with self.conn:
                self.conn.executemany(
                    """INSERT INTO samples
                       (ts, gpu_index, gpu_name, vram_used_mib, vram_total_mib,
                        util_pct, temp_c, power_w, ram_used_mib, ram_total_mib)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""", rows)

    def latest_samples(self) -> list[dict]:
        rows = self._all("SELECT * FROM samples WHERE ts = (SELECT MAX(ts) FROM samples)")
        return [dict(r) for r in rows]

    def record_cache_sample(self, ts: float, model: str | None, slot: dict):
        if not isinstance(slot, dict) or slot.get("n_ctx") is None:
            return
        nxt = slot.get("next_token") or {}
        if isinstance(nxt, list):
            nxt = nxt[0] if nxt else {}
        self._write(
            """INSERT INTO cache_samples
               (ts, model, slot_id, n_ctx, n_prompt_tokens, n_prompt_tokens_processed,
                n_prompt_tokens_cache, n_decoded, n_remain, is_processing)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (ts, model, slot.get("id"), slot.get("n_ctx"), slot.get("n_prompt_tokens"),
             slot.get("n_prompt_tokens_processed"), slot.get("n_prompt_tokens_cache"),
             slot.get("n_decoded"), (nxt or {}).get("n_remain"),
             int(bool(slot.get("is_processing")))))

    def latest_cache_samples(self) -> list[dict]:
        rows = self._all(
            """SELECT ts, model, slot_id, n_ctx, n_prompt_tokens,
                      n_prompt_tokens_processed, n_prompt_tokens_cache, n_decoded,
                      n_remain, is_processing
               FROM cache_samples WHERE ts = (SELECT MAX(ts) FROM cache_samples)
               ORDER BY slot_id""")
        return [dict(r) for r in rows]

    def cache_samples_since(self, since: float, limit: int = 2000) -> list[dict]:
        limit = max(1, min(limit, 20000))
        rows = self._all(
            """SELECT ts, model, slot_id, n_ctx, n_prompt_tokens,
                      n_prompt_tokens_processed, n_prompt_tokens_cache, n_decoded,
                      n_remain, is_processing
               FROM (SELECT * FROM cache_samples WHERE ts >= ? ORDER BY ts DESC LIMIT ?)
               ORDER BY ts, slot_id""", (since, limit))
        return [dict(r) for r in rows]

    def samples_since(self, since: float, limit: int = 2000) -> list[dict]:
        limit = max(1, min(limit, 20000))
        rows = self._all(
            """SELECT ts, gpu_index, gpu_name, vram_used_mib, vram_total_mib,
                      util_pct, temp_c, power_w, ram_used_mib, ram_total_mib
               FROM (SELECT * FROM samples WHERE ts >= ? ORDER BY ts DESC LIMIT ?)
               ORDER BY ts""", (since, limit))
        return [dict(r) for r in rows]

    # ------------------------------------------------------------- resumo
    def first_ts(self) -> float | None:
        """Instante do dado mais antigo da telemetria de historico (requests/timeline/swaps)."""
        vals = []
        for table in ("requests", "timeline", "swaps"):
            row = self._one(f"SELECT MIN(ts) AS t FROM {table}")
            if row and row["t"] is not None:
                vals.append(float(row["t"]))
        return min(vals) if vals else None

    def token_rows(self, since: float, models=None) -> list[tuple]:
        """(modelo, prompt, cache_read, completion) por pedido, para o custo simulado."""
        clause, extra = self._in_clause(models)
        return [(r["model"], r["prompt_tokens"], r["cache_read_tokens"], r["completion_tokens"])
                for r in self._all(
                    "SELECT model, prompt_tokens, cache_read_tokens, completion_tokens "
                    "FROM requests WHERE ts >= ?" + clause, (since,) + extra)]

    @staticmethod
    def _in_clause(models) -> tuple[str, tuple]:
        models = list(models or [])
        return (" AND model IN (%s)" % ",".join("?" * len(models)), tuple(models)) if models else ("", ())

    def seen_models(self) -> list[str]:
        return [r["model"] for r in self._all("SELECT DISTINCT model FROM requests")]

    def _loaded_by_model(self, lo: float, hi: float) -> dict[str, list[tuple[float, float]]]:
        """Intervalos em que cada modelo esteve na GPU (carregando, no ar ou descarregando), pela timeline."""
        prev = self._one("SELECT ts, model, state FROM timeline WHERE ts < ? ORDER BY ts DESC LIMIT 1", (lo,))
        pts = ([dict(prev)] if prev else []) + [dict(r) for r in self._all(
            "SELECT ts, model, state FROM timeline WHERE ts >= ? AND ts <= ? ORDER BY ts", (lo, hi))]
        raw: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for cur, nxt in zip(pts, pts[1:] + [{"ts": hi}]):
            if cur.get("model") and cur["state"] in ("ready", "starting", "stopping"):
                a, b = max(cur["ts"], lo), min(nxt["ts"], hi)
                if b > a:
                    raw[cur["model"]].append((a, b))
        return {m: self._merge(v) for m, v in raw.items()}

    def loaded_intervals(self, lo: float, hi: float | None = None, models=None) -> list[tuple[float, float]]:
        """Intervalos com algum dos `models` (ou qualquer um) na GPU."""
        by = self._loaded_by_model(lo, hi if hi is not None else time.time())
        want = set(models) if models else None
        return self._merge([iv for m, v in by.items() if want is None or m in want for iv in v])

    @staticmethod
    def _merge(raw: list[tuple[float, float]]) -> list[tuple[float, float]]:
        merged: list[list[float]] = []
        for a, b in sorted(raw):
            if b <= a:
                continue
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        return [(a, b) for a, b in merged]

    def request_intervals(self, lo: float, hi: float | None = None, models=None) -> list[tuple[float, float]]:
        """Intervalos em que algum pedido estava na GPU (da concessao ate o fim), unidos entre si.

        `requests.ts` e o fim do pedido; o inicio na GPU e ts - (total_s - queue_s).
        """
        hi = hi if hi is not None else time.time()
        clause, extra = self._in_clause(models)
        raw = []
        for r in self._all("SELECT ts, total_s, queue_s FROM requests WHERE ts >= ?" + clause, (lo,) + extra):
            end = float(r["ts"])
            start = end - max(0.0, float(r["total_s"] or 0.0) - float(r["queue_s"] or 0.0))
            if start <= hi:
                raw.append((max(start, lo), min(end, hi)))
        return self._merge(raw)

    # ------------------------------------------------------------- energia
    def _energy_index(self, lo: float, hi: float, lead_extra: float = 0.0):
        """Indice da energia medida (Wh, todas as GPUs) das amostras em [lo, hi): `energy(a, b)` = Wh das amostras com
        a <= ts < b, em O(log n). Cada amostra vale ate a proxima da mesma GPU; lacunas maiores que 10 s (orquestrador
        parado) nao contam. `lead_extra` deixa a ultima amostra do intervalo enxergar a proxima (que ainda fica)."""
        with self._lock:
            rows = self.conn.execute(
                """SELECT ts, power_w * MIN(COALESCE(next_ts - ts, 0), 10.0) / 3600.0
                   FROM (SELECT ts, power_w,
                                LEAD(ts) OVER (PARTITION BY gpu_index ORDER BY ts) AS next_ts
                         FROM samples WHERE ts >= ? AND ts < ? AND gpu_index >= 0 AND power_w IS NOT NULL)
                   WHERE ts < ? ORDER BY ts""", (lo, hi + lead_extra, hi)).fetchall()
        ts_arr = [r[0] for r in rows]
        cum = [0.0]
        for r in rows:
            cum.append(cum[-1] + (r[1] or 0.0))

        def energy(a: float, b: float) -> float:
            return cum[bisect_left(ts_arr, b)] - cum[bisect_left(ts_arr, a)] if b > a else 0.0
        return energy

    def _live_index(self):
        """(primeira amostra retida, energy) das amostras ainda retidas; reaproveitado por 20 s entre consultas."""
        now = time.time()
        hit = self._idx_cache
        if hit and now - hit[0] < 20.0:
            return hit[1], hit[2]
        row = self._one("SELECT MIN(ts) AS t FROM samples WHERE gpu_index >= 0 AND power_w IS NOT NULL")
        first = float(row["t"]) if row and row["t"] is not None else None
        energy = self._energy_index(first, now + 1.0) if first is not None else (lambda a, b: 0.0)
        self._idx_cache = (now, first, energy)
        return first, energy

    def _energy_range(self, lo: float, hi: float, energy, by_hour: bool = False, phases: bool = True) -> dict:
        """Energia por (hora ou None, modelo) em [lo, hi):
        `wh_active` (pedido do modelo na GPU), `wh_loaded` (modelo carregado) e, se `phases`, a energia e o tempo
        de prefill (da concessao ate o primeiro token; sem TTFT, tokens novos / prefill_tps) e de decode dos pedidos
        validos (ok e com saida), mais os tokens dos que terminam no intervalo. Pedidos simultaneos dividem a
        energia e o tempo do trecho igualmente (o researcher tem 2 slots)."""
        out: dict[tuple, dict] = {}

        def slot(h, m) -> dict:
            return out.setdefault((h, m), {"wh_active": 0.0, "wh_loaded": 0.0, "wh_pre": 0.0, "wh_dec": 0.0,
                                           "s_pre": 0.0, "s_dec": 0.0, "n": 0, "new_tokens": 0, "out_tokens": 0})

        def hour_of(t: float):
            return int(t // 3600) * 3600 if by_hour else None

        def pieces(a: float, b: float):
            if not by_hour:
                yield None, a, b
                return
            h = int(a // 3600) * 3600
            while h < b:
                yield h, max(a, h), min(b, h + 3600)
                h += 3600

        active_iv: dict[str, list] = defaultdict(list)
        reqs = []                                   # (inicio, fim_prefill, fim, modelo, novos, saida)
        for r in self._all(
                """SELECT model, ts, total_s, queue_s, ttft_s, prompt_tokens, cache_read_tokens,
                          completion_tokens, prefill_tps, status FROM requests WHERE ts > ?""", (lo,)):
            end = float(r["ts"])
            start = end - max(0.0, float(r["total_s"] or 0.0) - float(r["queue_s"] or 0.0))
            if start >= hi or end <= lo:
                continue
            active_iv[r["model"]].append((max(start, lo), min(end, hi)))
            out_t = int(r["completion_tokens"] or 0)
            if not phases or r["status"] != "ok" or out_t <= 0 or end <= start:
                continue
            prompt = int(r["prompt_tokens"] or 0)
            new = prompt - min(int(r["cache_read_tokens"] or 0), prompt)
            if r["ttft_s"] is not None:
                tf = start + min(float(r["ttft_s"]), end - start)
            elif r["prefill_tps"] and new > 0:
                tf = start + min(new / float(r["prefill_tps"]), end - start)
            else:
                continue
            reqs.append((start, tf, end, r["model"], new, out_t))
            if lo <= end < hi:
                x = slot(hour_of(end), r["model"])
                x["n"] += 1
                x["new_tokens"] += new
                x["out_tokens"] += out_t

        for model, raw in active_iv.items():
            for a, b in self._merge(raw):
                for h, pa, pb in pieces(a, b):
                    slot(h, model)["wh_active"] += energy(pa, pb)
        for model, ivs in self._loaded_by_model(lo, hi).items():
            for a, b in ivs:
                for h, pa, pb in pieces(a, b):
                    slot(h, model)["wh_loaded"] += energy(pa, pb)

        if reqs:
            bounds = {lo, hi}
            for st, tf, en, *_ in reqs:
                bounds.update(min(max(t, lo), hi) for t in (st, tf, en))
            if by_hour:
                h = int(lo // 3600) * 3600 + 3600
                while h < hi:
                    bounds.add(float(h))
                    h += 3600
            bounds = sorted(bounds)
            by_start = sorted(range(len(reqs)), key=lambda i: reqs[i][0])
            nxt = 0
            active: set[int] = set()
            for a, b in zip(bounds, bounds[1:]):
                while nxt < len(by_start) and reqs[by_start[nxt]][0] <= a:
                    active.add(by_start[nxt])
                    nxt += 1
                active = {i for i in active if reqs[i][2] > a}
                if not active:
                    continue
                e, sec, share = energy(a, b), b - a, 1.0 / len(active)
                for i in active:
                    x = slot(hour_of(a), reqs[i][3])
                    if a < reqs[i][1]:
                        x["wh_pre"] += e * share
                        x["s_pre"] += sec * share
                    else:
                        x["wh_dec"] += e * share
                        x["s_dec"] += sec * share
        return out

    _ROLL_COLS = ("wh_active", "wh_loaded", "wh_pre", "wh_dec", "s_pre", "s_dec", "n", "new_tokens", "out_tokens")

    def _rolled_until(self) -> float | None:
        """Ate onde o rollup ja cobre (instante do ultimo corte da poda); lotes contiguos, sem fresta entre eles."""
        row = self._one("SELECT v FROM energy_meta WHERE k = 'rolled_until'")
        return float(row["v"]) if row else None

    def _energy_totals(self, since: float, models=None, phases: bool = True) -> dict[str, dict]:
        """Energia por modelo desde `since`: rollup das horas ja podadas + amostras ainda retidas (sem lacuna)."""
        want = set(models) if models else None
        tot: dict[str, dict] = {}

        def add(model: str, vals: dict):
            if want is not None and model not in want:
                return
            t = tot.setdefault(model, {c: 0.0 for c in self._ROLL_COLS})
            for c in self._ROLL_COLS:
                t[c] += vals.get(c) or 0.0

        for r in self._all("SELECT model, " + ", ".join(f"SUM({c}) AS {c}" for c in self._ROLL_COLS)
                           + " FROM energy_hourly WHERE hour >= ? GROUP BY model", (int(since // 3600) * 3600,)):
            add(r["model"], dict(r))
        first, energy = self._live_index()
        if first is not None:
            rolled = self._rolled_until()
            live_lo = max(since, rolled if rolled is not None else first)
            for (_, model), vals in self._energy_range(live_lo, time.time(), energy, phases=phases).items():
                add(model, vals)
        return tot

    def gpu_energy(self, since: float, models=None) -> dict:
        """Energia das GPUs desde `since`, em Wh: `wh_active` enquanto havia pedido na placa e `wh_loaded` enquanto havia
        modelo carregado (fora disso, GPU ociosa e testes fora do orquestrador nao contam). `models` restringe a
        uma arquitetura. Soma o rollup por modelo e hora das amostras ja podadas com as retidas: sem lacuna."""
        now = time.time()
        tot = self._energy_totals(since, models, phases=False)
        return {"wh_active": sum(x["wh_active"] for x in tot.values()),
                "wh_loaded": sum(x["wh_loaded"] for x in tot.values()),
                "active_s": sum(b - a for a, b in self.request_intervals(since, now, models)),
                "loaded_s": sum(b - a for a, b in self.loaded_intervals(since, now, models))}

    def energy_by_model_phase(self) -> dict:
        """Energia por modelo e fase (prefill/decode) de todo o historico, para a tabela de precos do local."""
        tot = self._energy_totals(0.0, None, phases=True)
        first, _ = self._live_index()
        row = self._one("SELECT MIN(hour) AS h FROM energy_hourly")
        since = min([t for t in (first, float(row["h"]) if row and row["h"] is not None else None) if t is not None],
                    default=None)
        return {"since": since, "now": time.time(), "skipped": 0,
                "models": {m: {"n": int(x["n"]), "new_tokens": int(x["new_tokens"]), "out_tokens": int(x["out_tokens"]),
                               "wh_pre": x["wh_pre"], "wh_dec": x["wh_dec"], "s_pre": x["s_pre"], "s_dec": x["s_dec"]}
                           for m, x in tot.items() if x["n"]}}

    def peak_rates(self) -> dict[str, dict]:
        """Por modelo, so com o historico: pico real por pedido (p95 do que o servidor reportou) de decode e de prefill, e o
        ritmo de cache lido por segundo ocupado nos turnos quase so de cache (>= 10 mil tokens e >= 90% do prompt em cache)."""
        acc: dict[str, dict] = defaultdict(lambda: {"dec": [], "pre": [], "cache": 0.0, "busy": 0.0})
        for r in self._all(
                """SELECT model, status, queue_s, total_s, prompt_tokens, cache_read_tokens, completion_tokens,
                          decode_tps, prefill_tps FROM requests"""):
            m = acc[r["model"]]
            prompt = int(r["prompt_tokens"] or 0)
            cached = min(int(r["cache_read_tokens"] or 0), prompt)
            out = int(r["completion_tokens"] or 0)
            if r["decode_tps"] is not None and out >= 100:
                m["dec"].append(r["decode_tps"])
            if r["prefill_tps"] is not None and prompt - cached >= 2000:
                m["pre"].append(r["prefill_tps"])
            if r["status"] == "ok" and out > 0 and r["total_s"] is not None and prompt >= 10000 and cached >= 0.9 * prompt:
                m["cache"] += cached
                m["busy"] += max(0.01, float(r["total_s"]) - float(r["queue_s"] or 0.0))
        return {name: {"decode_p95": pct(m["dec"], 95), "prefill_p95": pct(m["pre"], 95),
                       "cache_tps": (m["cache"] / m["busy"]) if m["busy"] > 0 else None}
                for name, m in acc.items()}

    def summary(self, window_s: float | None, models=None) -> dict:
        now = time.time()
        if window_s is None:                    # "all time": do primeiro dado gravado ate agora
            first = self.first_ts()
            since = first if first is not None else now
            window_s = max(now - since, 1.0)
            all_time = True
        else:
            since = now - window_s
            all_time = False
        clause, extra = self._in_clause(models)
        rows = [dict(r) for r in self._all(
            """SELECT ts, model, aux, stream, status, queue_s, ttft_s, total_s,
                      prompt_tokens, completion_tokens, cache_read_tokens,
                      prefill_tps, decode_tps
               FROM requests WHERE ts >= ?""" + clause, (since,) + extra)]

        by_model: dict[str, dict] = {}
        all_ttft, all_queue, all_decode, all_prefill = [], [], [], []
        for r in rows:
            m = by_model.setdefault(r["model"], {
                "requests": 0, "aux": 0, "stream": 0, "errors": 0,
                "prompt_tokens": 0, "completion_tokens": 0, "cache_read_tokens": 0,
                "cache_prompt_tokens": 0, "cache_new_tokens": 0, "cache_hit_requests": 0,
                "ttft": [], "queue": [], "decode": [], "prefill": [],
            })
            m["requests"] += 1
            m["aux"] += int(bool(r["aux"]))
            m["stream"] += int(bool(r["stream"]))
            m["errors"] += int(r["status"] != "ok")
            prompt = r["prompt_tokens"] or 0
            cache = r["cache_read_tokens"] or 0
            m["prompt_tokens"] += prompt
            m["completion_tokens"] += r["completion_tokens"] or 0
            m["cache_read_tokens"] += cache
            m["cache_prompt_tokens"] += prompt
            m["cache_new_tokens"] += max(0, prompt - cache)
            if cache > 0:
                m["cache_hit_requests"] += 1
            if r["ttft_s"] is not None:
                m["ttft"].append(r["ttft_s"]); all_ttft.append(r["ttft_s"])
            if r["queue_s"] is not None:
                m["queue"].append(r["queue_s"]); all_queue.append(r["queue_s"])
            if r["decode_tps"] is not None:
                m["decode"].append(r["decode_tps"]); all_decode.append(r["decode_tps"])
            if r["prefill_tps"] is not None:
                m["prefill"].append(r["prefill_tps"]); all_prefill.append(r["prefill_tps"])

        # tempo que cada modelo "rodou": uniao dos intervalos dos pedidos (da concessao ate o fim; ts = fim)
        busy_iv: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for r in rows:
            if r["total_s"] is not None:
                end = float(r["ts"])
                busy_iv[r["model"]].append((max(since, end - max(0.0, r["total_s"] - (r["queue_s"] or 0.0))), end))
        for name, m in by_model.items():
            m["busy_s"] = sum(b - a for a, b in self._merge(busy_iv.get(name, [])))

        for m in by_model.values():
            m["ttft_p50"], m["ttft_p95"] = pct(m["ttft"], 50), pct(m["ttft"], 95)
            m["queue_p50"], m["queue_p95"] = pct(m["queue"], 50), pct(m["queue"], 95)
            m["decode_p50"], m["decode_p95"] = pct(m["decode"], 50), pct(m["decode"], 95)
            m["prefill_p50"], m["prefill_p95"] = pct(m["prefill"], 50), pct(m["prefill"], 95)
            m["cache_hit_rate"] = (round(100.0 * m["cache_read_tokens"] / m["cache_prompt_tokens"], 1)
                                   if m["cache_prompt_tokens"] else 0.0)
            for key in ("ttft", "queue", "decode", "prefill"):
                m.pop(key, None)

        # residencia por modelo a partir da timeline
        prev = self._one("SELECT ts, model, state FROM timeline WHERE ts < ? "
                         "ORDER BY ts DESC LIMIT 1", (since,))
        tl = [dict(r) for r in self._all(
            "SELECT ts, model, state FROM timeline WHERE ts >= ? ORDER BY ts", (since,))]
        points = ([dict(prev)] if prev else []) + tl + [{"ts": now, "model": None, "state": "end"}]
        active: dict[str, float] = defaultdict(float)
        loading: dict[str, float] = defaultdict(float)
        for cur, nxt in zip(points, points[1:]):
            dur = max(0.0, min(nxt["ts"], now) - max(cur["ts"], since))
            if dur <= 0 or not cur.get("model"):
                continue
            if cur["state"] == "ready":
                active[cur["model"]] += dur
            elif cur["state"] in ("starting", "stopping"):
                loading[cur["model"]] += dur

        sclause, sextra = self._in_clause(models)
        sclause = sclause.replace("model IN", "to_model IN")        # troca = carga do modelo que entrou
        swaps = [dict(r) for r in self._all(
            "SELECT ts, from_model, to_model, stop_s, start_s, ok FROM swaps WHERE ts >= ?" + sclause,
            (since,) + sextra)]
        swap_s = sum((s["stop_s"] or 0.0) + (s["start_s"] or 0.0) for s in swaps)
        swap_s = min(swap_s, window_s)
        residence = {
            model: {
                "ready_s": round(active.get(model, 0.0), 1),
                "ready_pct": round(100.0 * active.get(model, 0.0) / window_s, 1) if window_s else 0.0,
                "loading_s": round(loading.get(model, 0.0), 1),
            }
            for model in sorted(set(active) | set(loading) | set(by_model))
            if not models or model in models
        }

        total_prompt = sum(r["prompt_tokens"] or 0 for r in rows)
        total_cache = sum(r["cache_read_tokens"] or 0 for r in rows)
        totals = {
            "requests": len(rows),
            "aux": sum(int(bool(r["aux"])) for r in rows),
            "errors": sum(int(r["status"] != "ok") for r in rows),
            "prompt_tokens": total_prompt,
            "completion_tokens": sum(r["completion_tokens"] or 0 for r in rows),
            "cache_read_tokens": total_cache,
            "cache_new_tokens": sum(max(0, (r["prompt_tokens"] or 0) - (r["cache_read_tokens"] or 0))
                                    for r in rows),
            "cache_hit_requests": sum(1 for r in rows if (r["cache_read_tokens"] or 0) > 0),
            "cache_hit_rate": round(100.0 * total_cache / total_prompt, 1) if total_prompt else 0.0,
            "ttft_p50": pct(all_ttft, 50), "ttft_p95": pct(all_ttft, 95),
            "queue_p50": pct(all_queue, 50), "queue_p95": pct(all_queue, 95),
            "decode_p50": pct(all_decode, 50), "decode_p95": pct(all_decode, 95),
            "prefill_p50": pct(all_prefill, 50), "prefill_p95": pct(all_prefill, 95),
        }
        return {
            "window_s": window_s, "since": since, "now": now, "all_time": all_time,
            "models": by_model, "totals": totals, "residence": residence,
            "swaps": {
                "count": len(swaps),
                "errors": sum(1 for s in swaps if not s["ok"]),
                "seconds": round(swap_s, 1),
                "pct": round(100.0 * swap_s / window_s, 1) if window_s else 0.0,
                "recent": swaps[-20:],
            },
        }

    # ------------------------------------------------------------- consultores
    def seed_consultants(self, planners: dict | None, reviewers: dict | None):
        now = time.time()
        with self._lock:
            with self.conn:
                for kind, group in (("planner", planners or {}), ("reviewer", reviewers or {})):
                    for cid, spec in group.items():
                        enabled = 1 if (spec or {}).get("enabled", False) else 0
                        self.conn.execute(
                            """INSERT OR IGNORE INTO consultants_state
                               (kind, consultant, enabled, updated_ts) VALUES (?,?,?,?)""",
                            (kind, cid, enabled, now))

    def set_consultant(self, kind: str, consultant: str, enabled: bool) -> dict:
        now = time.time()
        self._write(
            """INSERT INTO consultants_state (kind, consultant, enabled, updated_ts)
               VALUES (?,?,?,?)
               ON CONFLICT(kind, consultant) DO UPDATE SET
                 enabled=excluded.enabled, updated_ts=excluded.updated_ts""",
            (kind, consultant, int(bool(enabled)), now))
        return {"kind": kind, "consultant": consultant, "enabled": bool(enabled)}

    def consultants(self) -> list[dict]:
        return [dict(r) for r in self._all(
            "SELECT kind, consultant, enabled, updated_ts FROM consultants_state "
            "ORDER BY kind, consultant")]

    def is_consultant_enabled(self, kind: str, consultant: str, default: bool = True) -> bool:
        row = self._one("SELECT enabled FROM consultants_state WHERE kind=? AND consultant=?",
                        (kind, consultant))
        return default if row is None else bool(row["enabled"])

    # ------------------------------------------------------------- ledger de consults
    def create_consult(self, rec: dict):
        cols = [c for c in rec if c in CONSULT_COLS]
        placeholders = ",".join("?" for _ in cols)
        self._write(f"INSERT OR REPLACE INTO consults ({','.join(cols)}) VALUES ({placeholders})",
                    tuple(rec[c] for c in cols))

    def update_consult(self, cid: str, **fields):
        cols = [c for c in fields if c in CONSULT_COLS and c != "id"]
        if not cols:
            return
        sets = ",".join(f"{c}=?" for c in cols)
        self._write(f"UPDATE consults SET {sets} WHERE id=?",
                    tuple(fields[c] for c in cols) + (cid,))

    def get_consult(self, cid: str) -> dict | None:
        row = self._one("SELECT * FROM consults WHERE id=?", (cid,))
        return dict(row) if row else None

    def list_consults(self, limit: int = 50, kind: str | None = None) -> list[dict]:
        if kind:
            rows = self._all("SELECT * FROM consults WHERE kind=? ORDER BY started_ts DESC LIMIT ?",
                             (kind, limit))
        else:
            rows = self._all("SELECT * FROM consults ORDER BY started_ts DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def mark_stale_consults(self, error: str = "ponte reiniciou"):
        self._write("UPDATE consults SET status='interrupted', ended_ts=?, error=COALESCE(error,?) "
                    "WHERE status='running'", (time.time(), error))

    # ------------------------------------------------------------- chats do dashboard
    def create_chat(self, title: str | None = None, model: str | None = None,
                    ts: float | None = None) -> dict:
        now = time.time() if ts is None else float(ts)
        chat_id = uuid.uuid4().hex
        clean = (title or "").strip() or DEFAULT_CHAT_TITLE
        self._write(
            "INSERT INTO chat_sessions (id, title, model, created_ts, updated_ts) "
            "VALUES (?,?,?,?,?)", (chat_id, clean, model or None, now, now))
        chat = self.get_chat(chat_id)
        assert chat is not None
        return chat

    def list_chats(self, limit: int = 50) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        rows = self._all(_CHAT_SELECT + " ORDER BY s.updated_ts DESC, s.rowid DESC LIMIT ?",
                         (limit,))
        return [dict(r) for r in rows]

    def get_chat(self, chat_id: str) -> dict | None:
        row = self._one(_CHAT_SELECT + " WHERE s.id=?", (chat_id,))
        return dict(row) if row else None

    def update_chat(self, chat_id: str, title: str | None = None,
                    model: str | None = None) -> dict | None:
        fields: dict[str, Any] = {}
        if title is not None:
            fields["title"] = title.strip() or DEFAULT_CHAT_TITLE
        if model is not None:
            fields["model"] = model.strip() or None
        if fields:
            sets = ",".join(f"{c}=?" for c in fields)
            self._write(f"UPDATE chat_sessions SET {sets} WHERE id=?",
                        tuple(fields.values()) + (chat_id,))
        return self.get_chat(chat_id)

    def delete_chat(self, chat_id: str) -> bool:
        with self._lock:
            with self.conn:
                cur = self.conn.execute("DELETE FROM chat_sessions WHERE id=?", (chat_id,))
                return cur.rowcount > 0

    def touch_chat(self, chat_id: str, ts: float | None = None) -> bool:
        now = time.time() if ts is None else float(ts)
        with self._lock:
            with self.conn:
                cur = self.conn.execute("UPDATE chat_sessions SET updated_ts=? WHERE id=?",
                                        (now, chat_id))
                return cur.rowcount > 0

    def add_chat_message(self, chat_id: str, role: str, content: str = "",
                         model: str | None = None, ts: float | None = None,
                         reasoning: str | None = None,
                         tool_calls: list | None = None,
                         tokens: dict | None = None,
                         error: str | None = None) -> dict | None:
        if role not in CHAT_ROLES:
            raise ValueError(f"role invalido: {role!r}")
        now = time.time() if ts is None else float(ts)
        content = "" if content is None else str(content)
        tool_json = (json.dumps(tool_calls, ensure_ascii=False, separators=(",", ":"))
                     if tool_calls else None)
        tokens_json = (json.dumps(tokens, ensure_ascii=False, separators=(",", ":"))
                       if tokens else None)
        with self._lock:
            with self.conn:
                chat = self.conn.execute(
                    "SELECT title FROM chat_sessions WHERE id=?", (chat_id,)).fetchone()
                if chat is None:
                    return None
                cur = self.conn.execute(
                    """INSERT INTO chat_messages
                       (chat_id, role, content, model, ts, reasoning, tool_calls,
                        tokens_json, error)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (chat_id, role, content, model, now, reasoning, tool_json,
                     tokens_json, error))
                msg_id = cur.lastrowid
                title = chat["title"]
                if role == "user" and content.strip() and (
                        not title or title == DEFAULT_CHAT_TITLE):
                    prior = self.conn.execute(
                        "SELECT 1 FROM chat_messages WHERE chat_id=? AND role='user' "
                        "AND TRIM(COALESCE(content,''))<>'' AND id<>? LIMIT 1",
                        (chat_id, msg_id)).fetchone()
                    if prior is None:
                        auto = chat_title(content)
                        if auto:
                            title = auto
                self.conn.execute(
                    "UPDATE chat_sessions SET title=?, updated_ts=? WHERE id=?",
                    (title, now, chat_id))
        row = self._one("SELECT * FROM chat_messages WHERE id=?", (msg_id,))
        return _chat_message(row) if row else None

    def list_chat_messages(self, chat_id: str, limit: int = 2000) -> list[dict]:
        limit = max(1, min(int(limit), 5000))
        rows = self._all(
            "SELECT * FROM chat_messages WHERE chat_id=? ORDER BY ts, id LIMIT ?",
            (chat_id, limit))
        return [_chat_message(r) for r in rows]

    def count_chat_messages(self, chat_id: str, role: str | None = None) -> int:
        if role:
            row = self._one("SELECT COUNT(*) AS n FROM chat_messages WHERE chat_id=? AND role=?",
                            (chat_id, role))
        else:
            row = self._one("SELECT COUNT(*) AS n FROM chat_messages WHERE chat_id=?", (chat_id,))
        return int(row["n"]) if row else 0

    # ------------------------------------------------------------- modo persistente (espelho do plugin)
    def upsert_persistent(self, rec: dict):
        cols = [c for c in rec if c in PERSISTENT_COLS]
        placeholders = ",".join("?" for _ in cols)
        updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "run_id")
        self._write(
            f"INSERT INTO persistent_runs ({','.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(run_id) DO UPDATE SET {updates}",
            tuple(rec[c] for c in cols))

    def get_persistent(self, run_id: str) -> dict | None:
        row = self._one("SELECT * FROM persistent_runs WHERE run_id=?", (run_id,))
        return _persistent_row(row) if row else None

    def list_persistent(self, limit: int = 30) -> list[dict]:
        limit = max(1, min(int(limit), 200))
        rows = self._all(
            "SELECT * FROM persistent_runs "
            "ORDER BY CASE WHEN state='active' THEN 0 ELSE 1 END, updated_ts DESC, run_id LIMIT ?",
            (limit,))
        return [_persistent_row(r) for r in rows]

    # ------------------------------------------------------------- retencao
    def _rollup_energy(self, samples_before: float):
        """Guarda em `energy_hourly`, por modelo e hora, a energia (ativa, com modelo no ar e por fase) das amostras que
        a poda vai apagar, na mesma transacao: o historico por arquitetura sobrevive aos 14 dias das amostras."""
        row = self.conn.execute("SELECT MIN(ts) FROM samples WHERE ts < ?", (samples_before,)).fetchone()
        if not row or row[0] is None:
            return
        lo = float(row[0])
        mark = self._rolled_until()
        if mark is not None and mark < lo:
            lo = mark                           # sem amostras na fresta = sem energia, mas os pedidos que terminam nela contam
        energy = self._energy_index(lo, samples_before, lead_extra=60.0)      # +60 s: a ultima amostra enxerga a seguinte
        res = self._energy_range(lo, samples_before, energy, by_hour=True)
        cols = self._ROLL_COLS
        self.conn.executemany(
            f"INSERT INTO energy_hourly(hour, model, {', '.join(cols)}) VALUES (?, ?, {', '.join('?' * len(cols))}) "
            f"ON CONFLICT(hour, model) DO UPDATE SET " + ", ".join(f"{c} = {c} + excluded.{c}" for c in cols),
            [(h, m, *[x[c] for c in cols]) for (h, m), x in res.items()])
        self.conn.execute("INSERT INTO energy_meta(k, v) VALUES('rolled_until', ?) "
                          "ON CONFLICT(k) DO UPDATE SET v = excluded.v", (samples_before,))
        self._idx_cache = None

    def purge(self, samples_before: float, history_before: float | None):
        """`history_before=None` guarda requests/swaps/timeline para sempre (dashboard "all time")."""
        with self._lock:
            with self.conn:
                self._rollup_energy(samples_before)
                self.conn.execute("DELETE FROM samples WHERE ts < ?", (samples_before,))
                self.conn.execute("DELETE FROM cache_samples WHERE ts < ?", (samples_before,))
                self._idx_cache = None
                if history_before is not None:
                    self.conn.execute("DELETE FROM requests WHERE ts < ?", (history_before,))
                    self.conn.execute("DELETE FROM swaps WHERE ts < ?", (history_before,))
                    self.conn.execute("DELETE FROM timeline WHERE ts < ?", (history_before,))
                    self.conn.execute("DELETE FROM persistent_runs WHERE state<>'active' AND updated_ts < ?",
                                      (history_before,))
