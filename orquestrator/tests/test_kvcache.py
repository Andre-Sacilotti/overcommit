"""Cache de KV em disco (orq/kvcache.py) contra o backend falso em modo llama-server de 1 slot.

O backend falso (tests/fake_backend.py com --slot-save-path) tokeniza, reaproveita o prefixo do unico
slot e grava arquivos no formato GGSQ do llama.cpp; o slot-log registra n_prompt/n_cached de cada chat.
Rodar: python3 -m pytest -q tests/test_kvcache.py
"""
import asyncio
import json
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

import httpx
import numpy as np
import pytest

from orq.kvcache import KVDiskCache, has_media, lcp, read_slot_tokens
from test_scheduler import Env

FAKE = Path(__file__).resolve().parent / "fake_backend.py"
NAME = "srv-planner"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Backend:
    """Um llama-server falso de 1 slot, reiniciavel (o slot some, o disco fica)."""

    def __init__(self, tmp: Path, bytes_per_token: int = 2000):
        self.tmp = tmp
        self.port = free_port()
        self.slots = tmp / "slots"
        self.slots.mkdir(exist_ok=True)
        self.log = tmp / "slot.jsonl"
        self.bpt = bytes_per_token
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen(
            [sys.executable, str(FAKE), "--port", str(self.port), "--name", NAME, "--log", str(self.tmp / "act.log"),
             "--slot-save-path", str(self.slots) + "/", "--slot-log", str(self.log),
             "--bytes-per-token", str(self.bpt)])
        for _ in range(100):
            try:
                if httpx.get(f"http://127.0.0.1:{self.port}/v1/models", timeout=1).status_code == 200:
                    return self
            except httpx.HTTPError:
                time.sleep(0.05)
        raise RuntimeError("backend falso nao subiu")

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc.wait(10)
            self.proc = None

    def events(self, ev: str | None = None):
        if not self.log.exists():
            return []
        rows = [json.loads(x) for x in self.log.read_text().splitlines()]
        return [r for r in rows if ev is None or r["ev"] == ev]


@pytest.fixture
def be(tmp_path):
    b = Backend(tmp_path).start()
    yield b
    b.stop()


def make_cache(be: Backend, **kw) -> tuple[KVDiskCache, list]:
    events: list = []
    cache = KVDiskCache(
        mid="planner", base_url=f"http://127.0.0.1:{be.port}", client=httpx.AsyncClient(timeout=30),
        directory=be.slots, key="k1", emit=lambda ev, **k: events.append((ev, k)),
        min_tokens=kw.pop("min_tokens", 50), slack_tokens=kw.pop("slack_tokens", 8), **kw)
    cache.scan()
    return cache, events


def conv(tag: str, turns: int, words: int = 40, first_words: int = 1500) -> list[dict]:
    """Mensagens de uma conversa de `turns` turnos: o primeiro e grande, cada seguinte acrescenta `words`."""
    msgs = [{"role": "system", "content": "voce e um agente " * 20}]
    for t in range(turns):
        n = first_words if t == 0 else words
        msgs.append({"role": "user", "content": " ".join(f"{tag}{t}x{i}" for i in range(n))})
        if t < turns - 1:
            msgs.append({"role": "assistant", "content": NAME})
    return msgs


async def turn(cache: KVDiskCache, be: Backend, messages: list[dict], epoch: int = 1):
    body = {"model": NAME, "messages": messages, "stream": False}
    await cache.before(body, epoch)
    r = await cache.client.post(f"http://127.0.0.1:{be.port}/v1/chat/completions", json=body)
    assert r.status_code == 200, r.text
    return r.json()["timings"]


# ----------------------------------------------------------------------------------------- formato
def test_read_slot_tokens_and_lcp(tmp_path):
    toks = [1, 5, 9, 12345, 7]
    packed = [0xFFFFFFFF, 1, len(toks), *toks, 0]
    p = tmp_path / "x.slot"
    p.write_bytes(struct.pack("<III", 0x67677371, 4, len(packed)) + struct.pack(f"<{len(packed)}I", *packed) + b"\0" * 64)
    assert read_slot_tokens(p).tolist() == toks
    # formato antigo: lista pura de tokens
    old = tmp_path / "old.slot"
    old.write_bytes(struct.pack("<III", 0x67677371, 4, 3) + struct.pack("<3I", 4, 5, 6) + b"\0" * 8)
    assert read_slot_tokens(old).tolist() == [4, 5, 6]
    # magic/versao errados, truncado, midia
    bad = tmp_path / "bad.slot"
    bad.write_bytes(struct.pack("<III", 0x12345678, 4, 1) + b"\0" * 16)
    assert read_slot_tokens(bad) is None
    bad.write_bytes(b"\0" * 5)
    assert read_slot_tokens(bad) is None
    media = [0xFFFFFFFF, 1, 2, 1, 2, 1, 0]
    bad.write_bytes(struct.pack("<III", 0x67677371, 4, len(media)) + struct.pack(f"<{len(media)}I", *media))
    assert read_slot_tokens(bad) is None
    assert read_slot_tokens(tmp_path / "nao-existe") is None
    a, b = np.array([1, 2, 3, 4]), np.array([1, 2, 9])
    assert lcp(a, b) == 2 and lcp(a, a) == 4 and lcp(a, None) == 0 and lcp(a, np.array([], dtype=int)) == 0


def test_has_media():
    assert not has_media({"messages": [{"role": "user", "content": "oi"},
                                       {"role": "user", "content": [{"type": "text", "text": "x"}]}]})
    assert has_media({"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]})


# ----------------------------------------------------------------------------------------- comportamento
def test_round_robin_conversations_hit_after_first_round(be):
    """3 conversas em rodizio no slot unico: sem cache cada pedido refaz tudo; com cache so o delta."""
    async def run():
        cache, events = make_cache(be)
        res = []
        for t in range(4):
            for tag in "ABC":
                tm = await turn(cache, be, conv(tag, t + 1))
                res.append((tag, t, tm["prompt_n"], tm["cache_n"]))
        return cache, events, res
    cache, events, res = asyncio.run(run())
    first = [r for r in res if r[1] == 0]
    later = [r for r in res if r[1] >= 1]
    # rodada 0: conversas novas (so o prefixo do system prompt e comum)
    assert all(r[2] > r[3] for r in first[1:])
    # rodadas seguintes: so o turno novo e processado (~45 tokens), o resto vem do cache/disco
    for tag, t, processed, cached in later:
        assert processed < 0.1 * (processed + cached), (tag, t, processed, cached)
    assert cache.stats.restores >= 6 and cache.stats.saves >= 6 and cache.stats.errors == 0
    # arquivos que sao prefixo de outro sao apagados: no maximo 1 por conversa (+ sobras de poucos tokens)
    assert len(cache.files) <= 4
    saves = [k for ev, k in events if ev == "kv_cache_save"]
    assert saves and all(k["match"] == 1.0 for k in saves if k["match"] is not None)   # tokenizacao == servidor
    assert not list(be.slots.glob("*.tmp"))


def test_same_conversation_never_touches_disk(be):
    async def run():
        cache, _ = make_cache(be)
        for t in range(5):
            tm = await turn(cache, be, conv("A", t + 1))
        return cache, tm
    cache, tm = asyncio.run(run())
    assert cache.stats.saves == 0 and cache.stats.restores == 0 and not cache.files
    assert tm["cache_n"] > 0


def test_backend_restart_recovers_from_disk(be):
    async def run():
        cache, _ = make_cache(be)
        await turn(cache, be, conv("A", 3), epoch=1)
        await turn(cache, be, conv("B", 3), epoch=1)       # grava A
        await cache.flush()                                  # como no _stop: grava B
        be.stop(); be.start()                                # slot vazio, disco intacto
        cache2, _ = make_cache(be)                           # indice reconstruido dos cabecalhos
        assert len(cache2.files) == 2
        tm = await turn(cache2, be, conv("A", 4), epoch=2)
        return tm
    tm = asyncio.run(run())
    assert tm["cache_n"] > 0.7 * (tm["cache_n"] + tm["prompt_n"])


def test_media_request_is_not_tracked(be):
    async def run():
        cache, events = make_cache(be)
        await turn(cache, be, conv("A", 3))
        body = {"model": NAME, "stream": False, "messages": [
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:,x"}}]}]}
        await cache.before(body, 1)
        return cache, events
    cache, events = asyncio.run(run())
    assert cache.cur is None and cache.stats.skipped == 1
    assert cache.stats.saves == 1            # o slot da conversa A foi guardado antes de ser perdido


def test_budget_drops_least_recently_used(be):
    async def run():
        cache, events = make_cache(be, max_bytes=1)         # nada cabe: so o mais novo fica
        for tag in "ABC":
            await turn(cache, be, conv(tag, 2))
        await cache.flush()
        return cache, events
    cache, events = asyncio.run(run())
    assert len(cache.files) == 1
    assert any(ev == "kv_cache_drop" and k["reason"] == "budget" for ev, k in events)


def test_scan_drops_other_keys_and_temp_files(be):
    async def run():
        cache, _ = make_cache(be)
        await turn(cache, be, conv("A", 2))
        await turn(cache, be, conv("B", 2))
        await cache.flush()
        return cache
    cache = asyncio.run(run())
    n = len(cache.files)
    assert n >= 1
    (be.slots / "k1-99999999.tmp").write_bytes(b"x")
    other = KVDiskCache(mid="planner", base_url="http://x", client=httpx.AsyncClient(), directory=be.slots,
                        key="outra-chave")
    other.scan()
    assert not other.files and not list(be.slots.iterdir())    # arquivos da chave antiga e o .tmp sumiram


def test_backend_error_never_fails_the_request(tmp_path):
    async def run():
        events = []
        cache = KVDiskCache(mid="planner", base_url="http://127.0.0.1:1", client=httpx.AsyncClient(timeout=2),
                            directory=tmp_path, key="k", emit=lambda ev, **k: events.append((ev, k)))
        await cache.before({"model": "x", "messages": [{"role": "user", "content": "oi"}]}, 1)
        return cache, events
    cache, events = asyncio.run(run())
    assert cache.stats.errors == 1 and events and events[0][0] == "kv_cache_error"


def test_small_gain_is_not_worth_a_restore(be):
    """Prefixo comum minusculo (so o system prompt): recomputar e mais barato que ler um arquivo."""
    async def run():
        cache, _ = make_cache(be, min_tokens=200)
        await turn(cache, be, conv("A", 3))
        await turn(cache, be, conv("B", 3))
        await turn(cache, be, conv("C", 3))
        return cache
    cache = asyncio.run(run())
    assert cache.stats.restores == 0


# ----------------------------------------------------------------------------------------- integracao
def test_scheduler_integration_round_robin(tmp_path):
    """Pelo agendador de verdade: kv_disk_cache no planner, 3 conversas, restauracao e /status."""
    slots = tmp_path / "kv"
    log = tmp_path / "slot.jsonl"
    e = Env(tmp_path, extra_cmd={"planner": ["--slot-log", str(log), "--bytes-per-token", "2000"]},
            model_extra={"planner": {"kv_disk_cache": {
                "enabled": True, "dir": str(slots), "min_tokens": 50, "slack_tokens": 8}}})
    try:
        for t in range(3):
            for tag in "ABC":
                r = httpx.post(e.base + "/v1/chat/completions", timeout=30, json={
                    "model": "planner", "messages": conv(tag, t + 1), "stream": False,
                    "tools": [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]})
                assert r.status_code == 200, r.text
        rows = [json.loads(x) for x in log.read_text().splitlines()]
        chats = [r for r in rows if r["ev"] == "chat"]
        assert len(chats) == 9
        for c in chats[3:]:                                   # rodadas 1 e 2: so o turno novo e processado
            assert c["n_processed"] < 0.1 * c["n_prompt"], c
        assert any(r["ev"] == "restore" for r in rows) and any(r["ev"] == "save" for r in rows)
        st = e.status()["kv_cache"]["planner"]
        assert st["restores"] >= 4 and st["errors"] == 0 and st["files"] >= 1
        # troca de modelo: o slot da conversa atual e gravado antes de descarregar o planner
        n_saves = sum(1 for r in rows if r["ev"] == "save")
        e.chat("coder")
        rows2 = [json.loads(x) for x in log.read_text().splitlines()]
        assert sum(1 for r in rows2 if r["ev"] == "save") >= n_saves
        e.assert_exclusive()
    finally:
        e.close()


def test_kv_cache_requires_single_inflight(tmp_path):
    import yaml
    from scheduler import load_config
    cfg = {"models": {"planner": {"port": 1, "cmd": ["x"], "max_inflight": 2, "kv_disk_cache": {"enabled": True}}}}
    (tmp_path / "c.yaml").write_text(yaml.safe_dump(cfg))
    with pytest.raises(SystemExit):
        load_config(str(tmp_path / "c.yaml"))
