"""Cache de KV em disco para backends llama-server de 1 slot (`-np 1`).

Problema: com varias conversas intercaladas (agente principal + subagentes) num motor de 1 slot,
cada pedido de uma conversa diferente descarta o KV da anterior e refaz o prefill (~150 s a 55K
tokens no planner). O cache de prompts em RAM do llama-server (`--cache-ram`) so guarda ~3 conversas
de ~3 GB; em rodizio de 6 conversas o LRU nunca acerta.

Aqui o orquestrador usa a API de slots do llama-server (`--slot-save-path`, `POST /slots/0?action=
save|restore`), que grava o KV *e os checkpoints de contexto* (necessarios para modelos com SWA, como o
Inkling) num arquivo. Os pedidos a um modelo com `max_inflight: 1` ja chegam serializados, entao antes
de cada um decidimos, de forma preguicosa:

  1. tokeniza o prompt (`/apply-template` + `/tokenize` do proprio servidor);
  2. se outro arquivo em disco cobre bem mais do prompt que o slot atual, grava o slot atual (se tiver
     conteudo que se perderia) e restaura esse arquivo;
  3. senao, se o pedido vai truncar o slot atual, grava-o antes.

Arquivos sao autodescritivos: os tokens ficam no cabecalho (formato do llama.cpp, ver `read_slot_tokens`),
entao o indice se reconstroi lendo cabecalhos, inclusive depois de reiniciar o orquestrador.
Nada aqui pode falhar o pedido: qualquer erro vira evento `kv_cache_error` e o pedido segue sem cache.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import httpx
import numpy as np

GGSQ_MAGIC = 0x67677371          # 'ggsq' (LLAMA_FILE_MAGIC_GGSQ)
GGSQ_VERSION = 4                 # LLAMA_STATE_SEQ_VERSION
TOKEN_NULL = 0xFFFFFFFF          # marcador do formato `server_tokens::serialize`
TOKENS_STATE_VERSION = 1


def read_slot_tokens(path: Path) -> np.ndarray | None:
    """Tokens do cabecalho de um arquivo de slot do llama-server (None se ilegivel/incompativel).

    Layout (u32 little-endian): magic, version, n_packed, packed[n_packed], <estado do KV...>.
    `packed` = [TOKEN_NULL, 1, n_tokens, tokens..., n_media(=0), ...]; versoes antigas gravavam a lista
    de tokens pura. Arquivos com midia (n_media > 0) nao sao usados (nao da para comparar prefixo).
    """
    try:
        with path.open("rb") as f:
            head = f.read(12)
            if len(head) < 12:
                return None
            magic, version, n_packed = np.frombuffer(head, dtype="<u4")
            if int(magic) != GGSQ_MAGIC or int(version) != GGSQ_VERSION:
                return None
            n_packed = int(n_packed)
            if n_packed < 1 or n_packed * 4 > path.stat().st_size - 12:
                return None
            packed = np.frombuffer(f.read(n_packed * 4), dtype="<u4")
    except OSError:
        return None
    if len(packed) != n_packed:
        return None
    if int(packed[0]) != TOKEN_NULL:
        return packed.astype(np.int32)           # formato antigo: lista pura
    if n_packed < 4 or int(packed[1]) != TOKENS_STATE_VERSION:
        return None
    n = int(packed[2])
    if 3 + n + 1 > n_packed:
        return None
    if int(packed[3 + n]) != 0:                   # chaves de midia
        return None
    return packed[3:3 + n].astype(np.int32)


def lcp(a: np.ndarray | None, b: np.ndarray | None) -> int:
    """Comprimento do prefixo comum de dois vetores de tokens."""
    if a is None or b is None:
        return 0
    n = min(len(a), len(b))
    if n == 0:
        return 0
    diff = np.flatnonzero(a[:n] != b[:n])
    return int(diff[0]) if len(diff) else n


def has_media(body: dict) -> bool:
    """True se alguma mensagem tem parte que nao e texto (imagem/audio/video): o slot nao grava midia."""
    for msg in body.get("messages") or []:
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") not in (None, "text"):
                    return True
    return False


@dataclass
class Entry:
    name: str
    tokens: np.ndarray       # prompt + resposta gerada, como o servidor gravou
    nbytes: int
    last_used: float
    core: int = 0            # parte do prompt (sem a resposta gerada): e o que o proximo turno reaproveita


@dataclass
class Current:
    """O que achamos que esta no slot: o ultimo prompt enviado (a resposta gerada nao e conhecida aqui)."""
    tokens: np.ndarray
    dirty: bool = True      # tem conteudo que nenhum arquivo cobre inteiro


@dataclass
class Stats:
    restores: int = 0
    saves: int = 0
    skipped: int = 0
    restored_tokens: int = 0
    errors: int = 0
    save_s: float = 0.0
    restore_s: float = 0.0


@dataclass
class KVDiskCache:
    mid: str
    base_url: str                        # http://127.0.0.1:<porta> do backend
    client: httpx.AsyncClient
    directory: Path
    key: str                             # identidade do modelo/KV: arquivos de outra chave sao apagados
    emit: Callable[..., None] = lambda *a, **k: None
    max_bytes: int = 60 << 30
    ttl_s: float = 48 * 3600
    min_tokens: int = 4096               # nao grava/restaura abaixo disto
    slack_tokens: int = 256              # tolerancia entre o fim do prompt anterior e o comeco do novo
    prefill_tps: float = 350.0           # prefill medido do modelo: decide se vale ler/gravar
    io_bytes_per_s: float = 1.0e9        # EMA medida de gravacao/leitura
    add_special: bool = True             # flag de /tokenize que reproduz a tokenizacao do chat
    slot: int = 0
    files: dict[str, Entry] = field(default_factory=dict)
    cur: Current | None = None
    epoch: int | None = None
    stats: Stats = field(default_factory=Stats)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _seq: int = 0

    # ------------------------------------------------------------------ indice
    def scan(self) -> None:
        """Reconstroi o indice lendo cabecalhos; apaga arquivos de outra chave e temporarios."""
        self.directory.mkdir(parents=True, exist_ok=True)
        self.files.clear()
        prefix = f"{self.key}-"
        for p in self.directory.iterdir():
            if not p.is_file():
                continue
            if not p.name.endswith(".slot") or not p.name.startswith(prefix):
                if p.name.endswith((".slot", ".tmp", ".bad")):
                    with contextlib.suppress(OSError):
                        p.unlink()
                continue
            toks = read_slot_tokens(p)
            if toks is None or len(toks) < self.min_tokens:
                with contextlib.suppress(OSError):
                    p.unlink()
                continue
            st = p.stat()
            m = re.search(r"-(\d+)\.slot$", p.name)
            core = min(int(m.group(1)), len(toks)) if m else len(toks)
            self.files[p.name] = Entry(p.name, toks, st.st_size, st.st_mtime, core)
        self._seq = int(time.time())
        self._enforce_budget()

    def total_bytes(self) -> int:
        return sum(e.nbytes for e in self.files.values())

    def _drop(self, name: str, reason: str) -> None:
        e = self.files.pop(name, None)
        with contextlib.suppress(OSError):
            (self.directory / name).unlink()
        if e is not None:
            self.emit("kv_cache_drop", model=self.mid, file=name, tokens=len(e.tokens),
                      gib=round(e.nbytes / 2**30, 2), reason=reason)

    def _enforce_budget(self, keep: str | None = None) -> None:
        now = time.time()
        for name, e in list(self.files.items()):
            if name != keep and now - e.last_used > self.ttl_s:
                self._drop(name, "ttl")
        while self.total_bytes() > self.max_bytes:
            victims = [e for e in self.files.values() if e.name != keep]
            if not victims:
                return
            self._drop(min(victims, key=lambda e: e.last_used).name, "budget")

    def _best_file(self, prompt: np.ndarray) -> tuple[Entry | None, int]:
        best, best_l = None, 0
        for e in self.files.values():
            n = lcp(prompt, e.tokens)
            if n > best_l:
                best, best_l = e, n
        return best, best_l

    def _covered(self, tokens: np.ndarray) -> int:
        """Quanto de `tokens` algum arquivo ja cobre (maior prefixo comum)."""
        return max((lcp(tokens, e.tokens) for e in self.files.values()), default=0)

    # ------------------------------------------------------------------ custo
    def _io_s(self, nbytes: float) -> float:
        return nbytes / max(self.io_bytes_per_s, 1e6)

    def _bytes_per_token(self) -> float:
        done = [e.nbytes / max(len(e.tokens), 1) for e in self.files.values()]
        return float(np.median(done)) if done else 45_000.0

    def _worth_restore(self, entry: Entry, gain: int) -> bool:
        if gain < self.min_tokens:
            return False
        return gain / self.prefill_tps > 1.5 * self._io_s(entry.nbytes)

    def _worth_save(self, uncovered: int, n_tokens: int) -> bool:
        if uncovered < self.slack_tokens or n_tokens < self.min_tokens:
            return False
        return uncovered / self.prefill_tps > self._io_s(self._bytes_per_token() * n_tokens)

    # ------------------------------------------------------------------ HTTP
    async def tokenize(self, body: dict) -> np.ndarray | None:
        """Tokens do prompt como o servidor os veria (None se o corpo tem midia ou o servidor recusa)."""
        if has_media(body):
            return None
        payload = {k: v for k, v in body.items() if k != "model"}   # o servidor le tools, template kwargs, etc.
        r = await self.client.post(f"{self.base_url}/apply-template", json=payload, timeout=60)
        if r.status_code != 200:
            return None
        prompt = r.json().get("prompt")
        if not isinstance(prompt, str):
            return None
        r = await self.client.post(f"{self.base_url}/tokenize", timeout=60,
                                   json={"content": prompt, "add_special": self.add_special,
                                         "parse_special": True})
        if r.status_code != 200:
            return None
        return np.asarray(r.json().get("tokens") or [], dtype=np.int32)

    async def _slot_call(self, action: str, filename: str) -> dict:
        r = await self.client.post(f"{self.base_url}/slots/{self.slot}", params={"action": action},
                                   json={"filename": filename}, timeout=600)
        if r.status_code != 200:
            raise RuntimeError(f"slots {action}: HTTP {r.status_code} {r.text[:200]}")
        return r.json()

    def _measure_io(self, nbytes: float, seconds: float) -> None:
        if nbytes > (64 << 20) and seconds > 0.01:
            self.io_bytes_per_s = 0.5 * self.io_bytes_per_s + 0.5 * (nbytes / seconds)

    async def save_slot(self, tokens_hint: np.ndarray | None, reason: str) -> Entry | None:
        """Grava o slot num arquivo novo, apaga os arquivos que ele substitui (prefixos dele)."""
        self._seq += 1
        tmp = f"{self.key}-{self._seq:08d}.tmp"
        t0 = time.monotonic()
        res = await self._slot_call("save", tmp)       # grava como .tmp: o indice so ve arquivo completo
        dt = time.monotonic() - t0
        tmp_path = self.directory / tmp
        toks = read_slot_tokens(tmp_path)
        if toks is None:
            head = b""
            with contextlib.suppress(OSError):
                head = tmp_path.read_bytes()[:48] if tmp_path.stat().st_size else b""
                bad = self.directory / "ultimo-ilegivel.bad"     # guarda 1 para diagnostico, sem acumular
                os.replace(tmp_path, bad)
            raise RuntimeError(f"arquivo gravado sem cabecalho legivel (inicio: {head.hex()})")
        core = len(toks) if tokens_hint is None else min(lcp(toks, tokens_hint), len(toks))
        name = f"{self.key}-{self._seq:08d}-{core}.slot"
        path = self.directory / name
        os.replace(tmp_path, path)
        nbytes = path.stat().st_size
        self._measure_io(nbytes, dt)
        entry = Entry(name, toks, nbytes, time.time(), core)
        # um arquivo cujo prompt este novo ja cobre (mesma conversa, turno anterior) nao serve mais. A folga
        # cobre o fim do prompt, que o template re-renderiza diferente no turno seguinte (ex.: o bloco de
        # raciocinio do generation prompt some do historico).
        for old in [e for e in self.files.values() if lcp(toks, e.tokens) >= e.core - self.slack_tokens]:
            self._drop(old.name, "superseded")
        self.files[name] = entry
        self.stats.saves += 1
        self.stats.save_s += dt
        # `match`: fracao do prompt que nossa tokenizacao reproduz do que o servidor gravou (deve ser ~1.0)
        match = None if tokens_hint is None or len(tokens_hint) == 0 else round(lcp(toks, tokens_hint) / len(tokens_hint), 4)
        self.emit("kv_cache_save", model=self.mid, file=name, tokens=len(toks), gib=round(nbytes / 2**30, 2),
                  seconds=round(dt, 2), reason=reason, match=match, files=len(self.files),
                  total_gib=round(self.total_bytes() / 2**30, 1))
        self._enforce_budget(keep=name)
        return entry

    async def restore_slot(self, entry: Entry, gain: int) -> None:
        t0 = time.monotonic()
        await self._slot_call("restore", entry.name)
        dt = time.monotonic() - t0
        self._measure_io(entry.nbytes, dt)
        entry.last_used = time.time()
        with contextlib.suppress(OSError):
            os.utime(self.directory / entry.name)
        self.stats.restores += 1
        self.stats.restored_tokens += gain
        self.stats.restore_s += dt
        self.emit("kv_cache_restore", model=self.mid, file=entry.name, tokens=len(entry.tokens),
                  gain_tokens=gain, seconds=round(dt, 2))

    # ------------------------------------------------------------------ decisao
    async def before(self, body: dict, epoch: int | None) -> None:
        """Chamado com o slot concedido e antes de enviar `body` ao backend. Nunca levanta."""
        async with self._lock:
            try:
                await self._before(body, epoch)
            except asyncio.CancelledError:
                raise
            except Exception as e:     # o pedido segue sem cache
                self.stats.errors += 1
                self.cur = None
                self.emit("kv_cache_error", model=self.mid, error=repr(e)[:300])

    async def _before(self, body: dict, epoch: int | None) -> None:
        if epoch != self.epoch:                       # backend reiniciou: slot vazio
            self.epoch, self.cur = epoch, None
        prompt = await self.tokenize(body)
        if prompt is None:                            # midia ou servidor recusou: so guarda o que havia
            await self._spill_current(0, "untracked")
            self.cur = None
            self.stats.skipped += 1
            return
        cur_lcp = lcp(prompt, self.cur.tokens) if self.cur else 0
        best, best_lcp = self._best_file(prompt)
        gain = best_lcp - cur_lcp
        if best is not None and self._worth_restore(best, gain):
            await self._spill_current(cur_lcp, "before_restore")
            await self.restore_slot(best, gain)
            self.cur = Current(prompt, dirty=True)
            return
        await self._spill_current(cur_lcp, "diverged")
        self.cur = Current(prompt, dirty=True)

    async def _spill_current(self, new_lcp: int, reason: str) -> None:
        """Grava o slot atual se o proximo pedido vai perder conteudo que nenhum arquivo cobre."""
        cur = self.cur
        if cur is None or not cur.dirty:
            return
        lost = len(cur.tokens) - new_lcp
        if lost <= self.slack_tokens:                 # continuacao da mesma conversa: nada se perde
            return
        if not self._worth_save(len(cur.tokens) - self._covered(cur.tokens), len(cur.tokens)):
            return
        await self.save_slot(cur.tokens, reason)
        cur.dirty = False

    async def flush(self) -> None:
        """Grava o slot atual (se valer a pena) antes de o backend ser descarregado."""
        async with self._lock:
            try:
                await self._spill_current(0, "flush")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.stats.errors += 1
                self.emit("kv_cache_error", model=self.mid, error=repr(e)[:300])
            self.cur = None

    def status(self) -> dict:
        s = self.stats
        return {"files": len(self.files), "gib": round(self.total_bytes() / 2**30, 2),
                "saves": s.saves, "restores": s.restores, "restored_tokens": s.restored_tokens,
                "skipped": s.skipped, "errors": s.errors, "save_s": round(s.save_s, 1),
                "restore_s": round(s.restore_s, 1), "io_gib_s": round(self.io_bytes_per_s / 2**30, 2),
                "cur_tokens": None if self.cur is None else len(self.cur.tokens)}


def cache_key(parts: list[str], paths: list[Path]) -> str:
    """Identidade do que define o formato do KV: argumentos do motor (sem porta/host) e arquivos do modelo."""
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode())
        h.update(b"\0")
    for p in paths:
        with contextlib.suppress(OSError):
            st = p.stat()
            h.update(f"{p}:{st.st_size}:{int(st.st_mtime)}".encode())
    return h.hexdigest()[:12]


def kv_settings(m: dict) -> dict | None:
    """Bloco `kv_disk_cache` do modelo, com defaults; None se desligado."""
    c = m.get("kv_disk_cache")
    if not isinstance(c, dict) or not c.get("enabled"):
        return None
    return {
        "dir": os.path.expanduser(str(c.get("dir") or "~/.local/state/orquestrator/kvcache")),
        "max_gib": float(c.get("max_gib", 60)),
        "ttl_h": float(c.get("ttl_h", 48)),
        "min_tokens": int(c.get("min_tokens", 4096)),
        "slack_tokens": int(c.get("slack_tokens", 256)),
        "prefill_tps": float(c.get("prefill_tps", 350)),
        "io_gib_s": float(c.get("io_gib_s", 1.0)),
        "add_special": bool(c.get("add_special", True)),
    }
