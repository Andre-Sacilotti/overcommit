"""Guarda de duplicata do opencode (orq/dupguard.py). Rodar: python3 -m pytest -q tests/test_dupguard.py"""
import asyncio
import json
import os
import socket
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from orq.dupguard import DupGuard, empty_completion, empty_sse, origin  # noqa: E402
from test_scheduler import Env, _events, _wait  # noqa: E402

TOOLS = [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]
SESS = {"x-opencode-session-id": "ses_test_dup_0001"}


# ---------- funcoes puras ----------

def test_normal_steps_are_not_duplicates():
    g = DupGuard()
    assert g.check("s", 338, 100.0) is None
    assert g.check("s", 340, 101.8) is None        # o passo seguinte de verdade: +2 mensagens, 1,8 s depois
    assert g.check("s", 342, 101.9) is None        # mesmo rapido, so e duplicata se tiver UMA a menos
    assert g.dropped == 0


def test_n_minus_one_right_after_is_a_duplicate_and_the_first_stays_the_reference():
    g = DupGuard()
    assert g.check("s", 340, 100.0, port=111) is None
    d = g.check("s", 339, 100.022, port=222)
    assert d == {"gap_ms": 22.0, "first_msgs": 340, "first_port": 111}
    assert g.dropped == 1
    assert g.check("s", 342, 101.5) is None        # o proximo passo normal nao e confundido
    assert g.check("s", 341, 101.52) == {"gap_ms": 20.0, "first_msgs": 342, "first_port": None}


def test_not_a_duplicate_outside_the_window_with_the_same_count_or_in_another_session():
    g = DupGuard()
    g.check("a", 340, 100.0)
    assert g.check("a", 339, 100.30) is None       # 300 ms depois: outro pedido, e vira a referencia
    g.check("b", 340, 100.0)
    assert g.check("b", 340, 100.01) is None       # mesma contagem
    assert g.check("c", 339, 100.01) is None       # outra sessao
    assert g.dropped == 0


def test_keeps_only_the_latest_sessions():
    g = DupGuard(keep=3)
    for i in range(5):
        g.check(f"s{i}", 10, 100.0 + i)
    assert list(g.last) == ["s2", "s3", "s4"]


def test_empty_sse_is_a_valid_stream():
    chunks = list(empty_sse("m"))
    assert chunks[-1] == "data: [DONE]\n\n"
    data = [json.loads(c[5:]) for c in chunks[:-1]]
    assert data[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    assert data[-1]["choices"][0]["finish_reason"] == "stop"
    assert all(d["object"] == "chat.completion.chunk" and d["model"] == "m" for d in data)
    with_usage = [json.loads(c[5:]) for c in list(empty_sse("m", True))[:-1]]
    assert with_usage[-1]["choices"] == [] and with_usage[-1]["usage"]["total_tokens"] == 0


def test_empty_completion_shape():
    d = empty_completion("m")
    assert d["choices"][0]["message"] == {"role": "assistant", "content": ""}
    assert d["choices"][0]["finish_reason"] == "stop" and d["usage"]["completion_tokens"] == 0


def test_origin_finds_the_process_that_owns_the_client_socket():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    cli = socket.create_connection(srv.getsockname())
    conn, _ = srv.accept()
    try:
        info = origin(cli.getsockname()[1])
        assert info["pid"] == os.getpid() and info["cwd"]
        assert origin(None) == {} and origin(1) == {}
    finally:
        conn.close()
        cli.close()
        srv.close()


# ---------- integracao: scheduler isolado + backend falso ----------

@pytest.fixture
def denv(tmp_path):
    e = Env(tmp_path, model_extra={"coder": {"dup_guard": True}})
    yield e
    e.close()


def body(model, n, work, stream=False):
    return {"model": model, "messages": [{"role": "user", "content": "x"}] * n, "stream": stream,
            "x_work_s": work, "tools": TOOLS}


async def pair(env, model, n_first, n_second, headers, gap=0.02, work=1.0, stream=False):
    """O primeiro pedido (demora `work` s) e, `gap` s depois, o segundo; devolve as duas respostas e o tempo do segundo."""
    url = env.base + "/v1/chat/completions"
    async with httpx.AsyncClient(timeout=60) as c:
        t1 = asyncio.create_task(c.post(url, json=body(model, n_first, work, stream), headers=headers))
        await asyncio.sleep(gap)
        t0 = time.time()
        r2 = await c.post(url, json=body(model, n_second, work, stream), headers=headers)
        dt = time.time() - t0
        return await t1, r2, dt


def of(env, kind):
    return [e for e in _events(env) if e["event"] == kind]


def test_the_duplicate_is_answered_at_once_and_never_reaches_the_backend(denv):
    r1, r2, dt = asyncio.run(pair(denv, "coder", 4, 3, SESS))
    assert r1.status_code == 200 and "x-orq-dup-dropped" not in r1.headers
    assert r2.status_code == 200 and r2.headers["x-orq-dup-dropped"] == "1"
    ch = r2.json()["choices"][0]
    assert ch["message"]["content"] == "" and ch["finish_reason"] == "stop"
    assert dt < 0.6                                # na fila atras do primeiro (1 s) levaria mais que isso
    assert _wait(lambda: len(of(denv, "dup_dropped")) == 1)
    assert [e["msgs"] for e in of(denv, "request")] == [4]
    d = of(denv, "dup_dropped")[0]
    assert (d["msgs"], d["first_msgs"], d["sub"]) == (3, 4, False) and d["gap_ms"] < 250
    assert d["pid"] == os.getpid() and d["first_pid"] == os.getpid()       # (este processo mandou os dois)
    assert d["port"] != d["first_port"] and d["n"] == 1


def test_the_duplicate_of_a_stream_is_a_valid_empty_stream(denv):
    r1, r2, dt = asyncio.run(pair(denv, "coder", 4, 3, SESS, stream=True))
    assert r1.status_code == 200 and r2.headers["x-orq-dup-dropped"] == "1"
    lines = [ln for ln in r2.text.splitlines() if ln.startswith("data:")]
    assert lines[-1] == "data: [DONE]"
    data = [json.loads(ln[5:]) for ln in lines[:-1]]
    assert data[-1]["choices"][0]["finish_reason"] == "stop"
    assert not any((c.get("delta") or {}).get("content") for d in data for c in d["choices"])
    assert [e["msgs"] for e in of(denv, "request")] == [4]


def test_a_model_without_dup_guard_forwards_both(denv):
    r1, r2, dt = asyncio.run(pair(denv, "researcher", 4, 3, SESS, work=0.3))
    assert r1.status_code == 200 and r2.status_code == 200 and "x-orq-dup-dropped" not in r2.headers
    assert sorted(e["msgs"] for e in of(denv, "request")) == [3, 4] and not of(denv, "dup_dropped")


def test_without_the_session_header_or_with_a_normal_next_step_both_are_forwarded(denv):
    r1, r2, dt = asyncio.run(pair(denv, "coder", 4, 3, {}, work=0.3))                 # sem cabecalho de sessao
    assert "x-orq-dup-dropped" not in r2.headers
    r3, r4, dt = asyncio.run(pair(denv, "coder", 4, 6, SESS, gap=0.3, work=0.3))      # +2 mensagens, 300 ms depois
    assert "x-orq-dup-dropped" not in r4.headers
    assert not of(denv, "dup_dropped") and len(of(denv, "request")) == 4
