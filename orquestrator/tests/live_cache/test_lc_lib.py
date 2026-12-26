"""Testes unitarios OFFLINE da suite ao vivo do cache (nada aqui fala com :8080 nem :18111).

Rodar:  cd ~/strata/orquestrator && python3 -m pytest -q tests/live_cache/test_lc_lib.py
(`pytest tests` ignora esta pasta: ver conftest.py.)  LC_TMPDIR=<pasta> escolhe onde ficam os temporarios.

Cobre: parsers do log do motor / orq.db / GET /park / /api/live com arquivos sinteticos, o --dry-run de todos os
cenarios, a recusa de rodar com o engine ocupado e a suite inteira contra o modelo offline lc_sim.py (perfil ideal:
tudo PASS; perfil legacy: o bug do cenario 4 e PEGO; perfil corrupt: a saida diferente e FAIL GRAVE).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import pytest

os.environ["LC_FORBID_LIVE"] = "1"      # rede de seguranca: qualquer conexao com :8080/:18111 levanta RuntimeError
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lc_lib as L  # noqa: E402
import lc_scenarios as SC  # noqa: E402
import lc_sim  # noqa: E402
import run_live_cache as RUN  # noqa: E402

SERVER_PY = Path.home() / "strata" / "wt" / "maya-project" / "serve" / "server.py"


@pytest.fixture
def work():
    d = Path(tempfile.mkdtemp(prefix="lc_test_", dir=os.environ.get("LC_TMPDIR") or None))
    yield d
    shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------------------------------------ puros

def test_conv_hash_is_fnv1a_63_bits_and_matches_server_park_tag():
    assert 0 < L.conv_hash("ses_x") < (1 << 63)
    assert L.conv_hash("ses_a") != L.conv_hash("ses_b")
    assert L.conv_hash(" ses_a ") == L.conv_hash("ses_a")
    if not SERVER_PY.exists():
        pytest.skip("serve/server.py ausente")
    src, on = [], False
    with open(SERVER_PY, encoding="utf-8") as f:          # (le por linhas: so a funcao park_tag)
        for ln in f:
            if ln.startswith("def park_tag("):
                on = True
            elif on and ln.startswith("def "):
                break
            if on:
                src.append(ln)
    ns: dict = {}
    exec("".join(src), ns)

    class H(dict):
        def get(self, k, d=None):
            return super().get(k, d)

    for sid in ("ses_lc123456_s04_S", "ses_ünï", "a" * 40):
        tag = ns["park_tag"](H({"x-opencode-session-id": sid}), {"tools": [1]})
        assert tag["conv"] == L.conv_hash(sid)
    assert ns["park_tag"](H({"x-opencode-session-id": "s"}), {}) is None          # sem tools: sem tag
    assert ns["park_tag"](H({"x-opencode-session-id": "s", "x-opencode-parent-session-id": "p"}), {"tools": [1]})["sub"] == 1


REAL_LINES = [
    ("12:39:19 [maya] park: gave up a parked conversation of 44905 positions (the least recently used)", "gave_up", 44905),
    ("10:48:34 [maya] park: gave up a parked subagent's conversation of 74377 positions (for the room)", "gave_up", 74377),
    ("07:36:03 [maya] park: dropped a parked conversation of 11008 positions (its session went on without it)", "dropped_parked", 11008),
    ("07:36:15 [maya] park: dropped the conversation in the model, 9005 positions (its session went on without it)", "dropped_model", 9005),
    ("12:29:25 [maya] park: out 78624 positions (rows from 54059) to the disk in 743 ms, 864 MiB written, 2.67 GiB pinned", "out_disk", 78624),
    ("19:02:28 [maya] park: out 94386 positions (rows from 45556) in 125 ms, 3.96 GiB pinned", "out", 94386),
    ("12:25:04 [maya] park: a parked conversation of 56020 positions to the disk: 1.92 GiB written in 1386 ms", "to_disk", 56020),
    ("12:25:05 [maya] park: in 54059 positions (its latest prompt) from the disk in 1466 ms", "in", 54059),
    ("12:44:04 [maya] park: in 11506 positions (its end) in 59 ms", "in", 11506),
    ("12:10:44 [maya] park: no room for a conversation of 11427 positions", "no_room", 11427),
    ("12:10:44 [maya] park: no room on the disk for a conversation of 11427 positions", "no_room_disk", 11427),
    ("19:00:00 [maya] park: kept the conversation in the model, 9000 positions (the request stays inside it: 120 new tokens)", "kept", 9000),
    ("19:00:00 [maya] park: back to the parked copy's point at 5942 (the ring had 0; the request differs at 5980 of 6000)", "back_copy", 5942),
    ("19:00:00 [maya] park: a write to /x failed: a conversation of 5 positions given up", "io_fail", 0),
    ("19:00:00 [maya] park: on - 4 conversations at most, 8.0 GiB of pinned RAM at most", "on", 0),
    ("19:00:00 [maya] park: something new", "other", 0),
]


@pytest.mark.parametrize("line,kind,n", REAL_LINES)
def test_parse_park_line(line, kind, n):
    ev = L.parse_park_line(line)
    assert ev is not None and ev.kind == kind and ev.n == n


def test_parse_park_line_details_and_non_park_lines():
    assert L.parse_park_line("19:02:31 [maya] reading the prompt: 2,048 of 14,769 tokens, 3 s so far") is None
    ev = L.parse_park_line(REAL_LINES[8][0])
    assert ev.nums[1] == "its end" and not ev.nums[2]
    ev = L.parse_park_line(REAL_LINES[7][0])
    assert ev.nums[1] == "its latest prompt" and ev.nums[2]            # `from the disk`
    assert "subagent" in L.parse_park_line(REAL_LINES[1][0]).raw
    kept = L.parse_park_line(REAL_LINES[11][0])
    assert kept.nums == ("9000", "120")


def test_reading_done_written_and_relevant_lines():
    lines = ["19:02:31 [maya] reading the prompt: 2,048 of 14,769 tokens, 3 s so far",
             "19:02:49 [maya] reading the prompt: 14,769 of 14,769 tokens, 21 s so far",
             "19:02:49 [maya] done: 8 tokens in 21 s (52.1 tok/s) (length, cancel=False)",
             "00:10:46 [maya] done: 0 tokens in 2 s (0.0 tok/s) (cancel, cancel=True)",
             "19:03:00 [maya] thinking: 66 of max 32768 tokens, 65.3 tok/s, 3 s",
             REAL_LINES[4][0], REAL_LINES[5][0]]
    assert L.reading_progress(lines) == [(2048, 14769), (14769, 14769)]
    d = L.done_lines(lines)
    assert [x["cancel"] for x in d] == [False, True] and d[1]["tokens"] == 0 and d[0]["reason"] == "length"
    assert L.fmt_done(lines) == "0 tokens, cancel, cancel=True"
    assert len(L.written_lines(lines)) == 1                  # so a linha `... written`
    assert len(L.relevant_lines(lines)) == 6                 # sem `thinking:`


def test_logtail_reads_only_from_the_mark_and_ignores_a_partial_last_line(work):
    p = work / "coder-ink.log"
    p.write_text("antigo 1\nantigo 2\n")
    t = L.LogTail(str(p))
    m = t.mark()
    assert t.read_since(m) == []
    with open(p, "a") as f:
        f.write("novo 1\nnovo 2\nparcial")
    assert t.read_since(m) == ["novo 1", "novo 2"]
    assert t.read_since(m, partial=True)[-1] == "parcial"
    with open(p, "a") as f:
        f.write(" completa\n")
    assert t.read_since(m)[-1] == "parcial completa"
    p.write_text("recomecou\n")                              # arquivo truncado/rodado: le tudo
    assert t.read_since(m) == ["recomecou"]
    assert L.LogTail(str(work / "nao-existe")).read_since(0) == []
    assert L.LogTail(str(work / "nao-existe")).mark() == 0


def _db(path: Path) -> None:
    c = sqlite3.connect(path)
    c.execute(lc_sim.REQUESTS_SCHEMA)
    c.commit()
    c.close()


def _insert(path: Path, ts: float, prompt, cache, status="ok", model="coder-ink") -> None:
    c = sqlite3.connect(path)
    c.execute("INSERT INTO requests (ts, model, status, http_status, total_s, prompt_tokens, completion_tokens, cache_read_tokens)"
              " VALUES (?,?,?,?,?,?,?,?)", (ts, model, status, 200, 1.5, prompt, 8, cache))
    c.commit()
    c.close()


def test_db_rows_since_wait_row_pick_row_and_last_ts(work):
    p = work / "orq.db"
    _db(p)
    db = L.DB(str(p))
    assert db.last_ts() is None and db.rows_since(0) == []
    t0 = time.time()
    _insert(p, t0 - 100, 6000, 0)
    _insert(p, t0 + 1, 6100, 6000)
    _insert(p, t0 + 2, 6200, None)                 # cache 0 sai como NULL (_int(0) or ... -> None)
    _insert(p, t0 + 3, 7000, 100, model="outro")
    rows = db.rows_since(t0, "coder-ink")
    assert [r["prompt_tokens"] for r in rows] == [6100, 6200]
    assert L.pick_row(rows)["prompt_tokens"] == 6200
    assert L.pick_row(rows, expect_prompt=6100)["prompt_tokens"] == 6100
    assert L.pick_row([]) is None
    assert db.wait_row(t0, "coder-ink", timeout=1)["prompt_tokens"] == 6200
    assert db.wait_row(t0, "coder-ink", timeout=1, expect_prompt=6100)["prompt_tokens"] == 6100
    assert db.wait_row(t0 + 10, "coder-ink", timeout=0.3) is None
    assert db.wait_row(t0, "coder-ink", timeout=0.3, statuses=("client_gone",)) is None
    assert db.last_ts() == pytest.approx(t0 + 3)
    r = L.Result(row=rows[1])
    assert r.cache == 0 and r.prompt == 6200 and r.cold == 6200            # NULL = 0
    r = L.Result(usage={"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 40}})
    assert (r.prompt, r.cache, r.cold) == (100, 40, 60)                    # sem linha no banco: cai no `usage`
    r = L.Result(log=["x [maya] reading the prompt: 4,096 of 11,535 tokens, 5 s so far"])
    assert r.prompt == 11535                                               # cancelado: o total vem do log


def test_db_is_opened_read_only(work):
    p = work / "orq.db"
    _db(p)
    c = L.DB(str(p))._conn()
    with pytest.raises(sqlite3.OperationalError):
        c.execute("INSERT INTO requests (ts, model) VALUES (1, 'x')")
    c.close()


def test_config_dup_guard_reads_the_models_own_block(work):
    p = work / "config.yaml"
    p.write_text("models:\n  other:\n    dup_guard: true\n  coder-ink:        # comentario\n    port: 1\n"
                 "    # dup_guard: true (comentado)\n    dup_guard: false   # DESLIGADO\n  coder-ink-v2:\n    dup_guard: true\n"
                 "consultants:\n  x: 1\n")
    assert L.config_dup_guard(str(p), "coder-ink") is False
    assert L.config_dup_guard(str(p), "coder-ink-v2") is True
    assert L.config_dup_guard(str(p), "other") is True
    assert L.config_dup_guard(str(p), "ausente") is None
    assert L.config_dup_guard(str(work / "nao-existe.yaml"), "coder-ink") is None
    p.write_text("models:\n  coder-ink:\n    port: 1\n  b:\n    dup_guard: true\n")      # sem a chave no bloco dele
    assert L.config_dup_guard(str(p), "coder-ink") is None
    real = Path(L.Env().config_path)
    if real.exists():                                                                   # o config de verdade: so le
        assert L.config_dup_guard(str(real), "coder-ink") in (True, False, None)


def test_scenario_13_is_skipped_when_the_config_says_dup_guard_false(work):
    cfg = work / "config.yaml"
    cfg.write_text(f"models:\n  \"{L.Env().model}\":\n    dup_guard: false\n")
    env = L.Env(config_path=str(cfg))
    ctx = L.Ctx(env, _args(), L.Client(env), 13, "g", "abc123", dry=False, out=lambda s: None)
    res = L.run_scenario(13, "g", SC.SCENARIOS[13].fn, ctx)           # (nao chega a mandar pedido nenhum)
    assert res.status == "SKIP" and "dup_guard: false" in res.error and "--dup-force" in res.error


LIVE_OK = {"status": {"state": "ready", "current": "coder-ink", "inflight": {}, "waiting": []}}


def test_idle_report_cases():
    now = 1000.0
    assert L.idle_report(LIVE_OK, now - 120, now, "coder-ink").ok
    assert L.idle_report(LIVE_OK, None, now, "coder-ink").ok                 # banco vazio
    r = L.idle_report(LIVE_OK, now - 20, now, "coder-ink")
    assert not r.ok and "terminou ha 20 s" in r.reasons[0]
    busy = {"status": {"state": "ready", "current": "coder-ink", "inflight": {"coder-ink": 1}, "waiting": [{"model": "x"}]}}
    r = L.idle_report(busy, now - 500, now, "coder-ink")
    assert not r.ok and len(r.reasons) == 2
    zero = {"status": {"state": "ready", "current": "coder-ink", "inflight": {"coder-ink": 0}, "waiting": []}}
    assert L.idle_report(zero, None, now, "coder-ink").ok                    # contador 0 nao conta
    other = {"status": {"state": "ready", "current": "outro", "inflight": {}, "waiting": []}}
    assert "nao esta carregado" in L.idle_report(other, None, now, "coder-ink").reasons[0]
    assert not L.idle_report(None, None, now, "coder-ink").ok


PARK_JS = {"engine": {"model": {"conv": "111", "sub": 0, "pos": 6000, "slot": 1},
                      "tot": {"ins": 2, "outs": 3, "drops": 0, "evicts": 1, "noroom": 0, "wr_b": 0},
                      "slots": [{"i": 0, "used": 1, "conv": "222", "sub": 1, "pos": 5000, "disk": 0, "wr_b": 0},
                                {"i": 1, "used": 1, "conv": "111", "sub": 0, "pos": 5990, "disk": 1, "wr_b": 4 << 20},
                                {"i": 2, "used": 0, "conv": "0", "sub": 0, "pos": 0, "disk": 0, "wr_b": 0}]}}


def test_park_helpers():
    f = L.park_find(PARK_JS, 111)
    assert f["where"] == "model" and f["pos"] == 6000 and f["also_model"] and f["disk"] == 1 and f["wr_b"] == 4 << 20
    f = L.park_find(PARK_JS, "222")
    assert f["where"] == "slot" and f["slot"] == 0 and f["sub"] == 1 and f["disk"] == 0
    assert L.park_find(PARK_JS, 999)["where"] is None and L.park_find(PARK_JS, 999)["slots"] == []
    assert L.park_find(None, 1)["where"] is None
    assert L.park_free_slots(PARK_JS) == 1 and L.park_free_slots({}) is None
    b = L.park_brief(PARK_JS, {"111": "S", "222": "B1"})
    assert "modelo=S@6000" in b and "[0:B1(sub)@5000" in b and "disco" in b and "evicts=1" in b
    assert "sem `engine`" in L.park_brief(None)


def test_env_never_prints_the_key_and_guards_live_ports():
    e = L.Env(api_key="segredo-123")
    assert "segredo-123" not in repr(e)
    with pytest.raises(RuntimeError):
        L.http_get_json("http://127.0.0.1:18111/park")
    with pytest.raises(RuntimeError):
        L.Client(L.Env()).ask("x", "s", [L.U("oi")])


def test_filler_is_deterministic_unique_and_sized():
    a, b = L.filler("AAAAAA", 10), L.filler("BBBBBB", 10)
    assert a == L.filler("AAAAAA", 10) and a != b and a.count("\n") == 9
    assert L.new_tag() != L.new_tag()
    assert 5000 < L.est_tokens(L.filler("X", 170)) < 7000                       # ~6K tokens com --lines 170
    assert L.est_tokens([L.U(L.filler("X", 100)), L.A("OK")]) > 3400
    assert L.A_call(1)["tool_calls"][0]["id"] == L.T(1, "r")["tool_call_id"]


def test_table_and_failure_detail_render():
    r = L.ScenarioResult(4, "cauda apos troca do park (BUG)")
    r.checks = [L.Check("S3 reusa S1", "cache_read >= 90% (5372)", "cache_read=0 (0.0%)", False),
                L.Check("pre", "x", "y", True), L.Check("saida", "igual", "difere", False, grave=True)]
    r.status = "FAIL"
    r.steps = [L.Step("S3", "S", 3, 5969, 0, 5969, 9.2, None, "ok", False, ["19:00:00 [maya] park: in 5942 positions (its end) in 4 ms"], "modelo=S@6000")]
    r.notes = ["uma nota"]
    t = L.format_table([r, L.ScenarioResult(14, "grande", status="SKIP", error="so com --large")])
    assert "FAIL GRAVE" in t and "PASS" in t and "SKIP" in t and "so com --large" in t
    d = L.failure_detail(r)
    assert "FALHOU: S3 reusa S1" in d and "park: in 5942" in d and "modelo=S@6000" in d and "uma nota" in d


# ------------------------------------------------------------------------------------------------ dry-run

def _args(**kw):
    ns = dict(lines=170, large=True, large_lines=3000, pressure=2, rounds=2, dup_gap_ms=25.0, equiv_direct=False,
              dup_force=False)
    ns.update(kw)
    return argparse.Namespace(**ns)


def test_every_scenario_runs_in_dry_run_without_a_client_and_documents_itself():
    assert sorted(SC.SCENARIOS) == list(range(1, 15))
    for n, scn in SC.SCENARIOS.items():
        doc = scn.doc
        for key in ("Testa:", "Por que:", "Esperado", "Sintoma", "Criterio:"):
            assert key in doc, f"cenario {n}: falta `{key}` na docstring"
        lines: list[str] = []
        ctx = L.Ctx(L.Env(), _args(), None, n, scn.name, "abc123", dry=True, out=lines.append)
        res = L.run_scenario(n, scn.name, scn.fn, ctx)
        assert res.status == "DRY" and not res.error, (n, res.error)
        assert res.steps and res.checks and all(c.ok is None for c in res.checks)
        assert any("esperado" in x for x in lines)


def test_scenario_14_skips_without_large():
    ctx = L.Ctx(L.Env(), _args(large=False), None, 14, "g", "abc123", dry=True, out=lambda s: None)
    assert L.run_scenario(14, "g", SC.SCENARIOS[14].fn, ctx).status == "SKIP"


def test_sessions_are_unique_per_run_and_short_enough_for_park():
    a = L.Ctx(L.Env(), _args(), None, 4, "x", "aaaaaa", dry=True)
    b = L.Ctx(L.Env(), _args(), None, 4, "x", "bbbbbb", dry=True)
    s1, s2 = a.sess("S"), b.sess("S")
    assert s1 != s2 and len(s1) <= 40 and s1.startswith("ses_lc")
    assert a.name_map()[str(L.conv_hash(s1))] == "S"


def test_cli_list_describe_and_dry_run(capsys):
    assert RUN.main(["--list"]) == 0
    out = capsys.readouterr().out
    assert " 4  cauda apos troca do park (BUG)" in out and "[--large]" in out
    assert RUN.main(["--describe", "4"]) == 0
    assert "Sintoma no engine atual" in capsys.readouterr().out
    assert RUN.main(["--describe", "99"]) == 2
    assert RUN.main(["--dry-run", "--only", "1,3-4"]) == 0
    out = capsys.readouterr().out
    assert "cenarios=[1, 3, 4]" in out and "DRY" in out
    assert RUN.main(["--dry-run", "--only", "77"]) == 2
    assert RUN.parse_only("1, 3-5,9") == [1, 3, 4, 5, 9]


def test_cli_does_not_run_scenario_14_without_large(capsys):
    assert RUN.main(["--dry-run"]) == 0
    assert "14. conversa grande" not in capsys.readouterr().out
    assert RUN.main(["--dry-run", "--large"]) == 0
    assert "14. conversa grande" in capsys.readouterr().out


# ------------------------------------------------------------------------------------------------ pilha simulada

@pytest.fixture
def stack():
    s = lc_sim.SimStack("ideal")
    s.start()
    yield s
    s.stop()


def test_gate_refuses_a_busy_or_recently_used_engine_unless_forced(stack, capsys):
    env = L.Env()
    stack.apply(env)
    client = L.Client(env)
    args = argparse.Namespace(force=False)
    assert RUN.gate(client, env, args)                              # ocioso: pode
    stack.inflight = 1
    assert not RUN.gate(client, env, args)
    assert "ha pedidos em voo" in capsys.readouterr().out
    assert RUN.gate(client, env, argparse.Namespace(force=True))
    stack.inflight = 0
    r = client.ask("x", "ses_gate_1", [L.U(L.filler("GATE", 5))])       # um pedido acaba de terminar
    assert r.ok()
    assert not RUN.gate(client, env, args)
    assert "terminou ha" in capsys.readouterr().out


def test_client_measures_cache_from_db_and_log_and_detects_dup_guard(stack):
    env = L.Env()
    stack.apply(env)
    env.min_gap_s = 0.0
    c = L.Client(env)
    u = L.U(L.filler("MEAS", 170) + "\nQuestion 1")
    r1 = c.ask("a", "ses_meas_1", [u])
    r2 = c.ask("b", "ses_meas_1", [u, L.A("OK"), L.U("Question 2")])
    assert r1.ok() and r2.ok() and r1.prompt > 4096 and r1.cache == 0
    assert r2.cache >= r1.prompt - 1 and r2.row["status"] == "ok" and r2.total_s >= 0
    assert L.done_lines(r2.log) and L.reading_progress(r2.log)
    time.sleep(0.3)
    r3 = c.ask("c", "ses_meas_1", [u, L.A("OK"), L.U("Question 2"), L.A("YES"), L.U("Question 3")], expect_row=True)
    assert r3.cache > 0
    # duplicata: N-1 mensagens logo depois de N (< 250 ms): descartada pelo guarda de verdade
    full = [u, L.A("OK"), L.U("Question 2"), L.A("YES"), L.U("Question 3"), L.A("OK"), L.U("Question 4")]
    c.ask("n", "ses_meas_1", full)
    d = c.ask("n-1", "ses_meas_1", full[:-1], expect_row=False, use_db=False)
    assert d.dup_dropped and d.usage.get("prompt_tokens") == 0 and d.elapsed < 0.5


def test_stream_cancel_in_prefill_and_in_generation_are_seen_by_the_model_of_the_engine(stack):
    env = L.Env()
    stack.apply(env)
    env.min_gap_s = 0.0
    c = L.Client(env)
    u = L.U(L.filler("CNCL", 170) + "\nQuestion 1")
    r1 = c.ask("a", "ses_cancel_1", [u])
    big = L.U(L.filler("CNCL2", 340) + "\nQuestion 2")
    rc = c.ask("c", "ses_cancel_1", [u, L.A("OK"), big], stream=True, cancel=L.Cancel("prefill"))
    assert rc.cancelled and "prefill" in rc.cancel_note and rc.row["status"] == "client_gone"
    assert L.done_lines(rc.log)[-1]["cancel"] is True and rc.prompt > r1.prompt        # total vem de `reading the prompt`
    rg = c.ask("g", "ses_cancel_1", [u, L.A("OK"), L.U("Count from 1 to 400, one number per line.")], stream=True,
               max_tokens=800, cancel=L.Cancel("generation", min_chunks=5))
    assert rg.cancelled and rg.chunks >= 5 and L.done_lines(rg.log)[-1]["tokens"] > 0


def test_stream_client_reads_chunked_http11_like_uvicorn_and_cancel_closes_the_connection():
    """O orquestrador de verdade responde em HTTP/1.1 chunked (uvicorn): o leitor de SSE e o cancelamento tem de
    funcionar assim tambem (a pilha simulada responde HTTP/1.0 sem Content-Length)."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    seen = {"sent": 0, "broken": False}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            def chunk(b: bytes):
                self.wfile.write(f"{len(b):x}\r\n".encode() + b + b"\r\n")
                self.wfile.flush()

            try:
                chunk(b": keep-alive\n\n")
                for i in range(60):
                    chunk(b"data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": f"t{i} "}}]}).encode() + b"\n\n")
                    seen["sent"] += 1
                    time.sleep(0.03)
                chunk(b"data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                                              "usage": {"prompt_tokens": 7, "prompt_tokens_details": {"cached_tokens": 3}}}).encode() + b"\n\n")
                chunk(b"data: [DONE]\n\n")
                self.wfile.write(b"0\r\n\r\n")
            except OSError:
                seen["broken"] = True

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        env = L.Env(orq_url=f"http://127.0.0.1:{httpd.server_address[1]}", db_path="/nonexistent/orq.db",
                    log_path="/nonexistent/x.log", api_key="k")
        c = L.Client(env)
        full = c.ask("completo", "s1", [L.U("oi")], stream=True, use_db=False, settle=False)
        assert full.ok() and not full.cancelled and full.chunks == 60 and full.text.startswith("t0 t1 ")
        assert full.usage["prompt_tokens"] == 7 and full.cache == 3 and full.finish == "stop"
        seen.update(sent=0, broken=False)
        cut = c.ask("cancelado", "s1", [L.U("oi")], stream=True, use_db=False, settle=False,
                    cancel=L.Cancel("generation", min_chunks=5))
        assert cut.cancelled and 5 <= cut.chunks <= 7
        time.sleep(0.6)
        assert seen["broken"] and seen["sent"] < 40               # o servidor viu a conexao cair
    finally:
        httpd.shutdown()
        httpd.server_close()


def _run(profile: str, only: str, work: Path, capsys, extra=()):
    out = work / f"{profile}.json"
    rc = RUN.main(["--sim", profile, "--yes", "--only", only, "--json", str(out), *extra])
    data = json.loads(out.read_text())
    return rc, {r["num"]: r for r in data["results"]}, capsys.readouterr().out


def test_suite_against_ideal_model_all_pass(work, capsys):
    rc, res, out = _run("ideal", "1-13", work, capsys)
    assert {n: r["status"] for n, r in res.items()} == {n: "PASS" for n in range(1, 14)}, out[-3000:]
    assert rc == 0


def test_suite_catches_the_known_tail_bug_in_legacy_model(work, capsys):
    rc, res, out = _run("legacy", "1,4,5,12", work, capsys)
    assert rc == 1
    assert res[1]["status"] == "PASS" and res[5]["status"] == "PASS"          # controles passam com o bug
    assert res[4]["status"] == "FAIL"
    bad = [c for c in res[4]["checks"] if c["ok"] is False]
    assert len(bad) == 1 and "S3" in bad[0]["name"] and "cache_read=0" in bad[0]["measured"]
    assert "=== 4 cauda apos troca do park (BUG): FAIL ===" in out
    assert "park: in" in out and "modelo=S@" in out                           # trechos do log e da tabela do park
    assert res[12]["status"] == "FAIL"                                         # teste vacuo e acusado


def test_suite_flags_silent_corruption_as_grave(work, capsys):
    rc, res, out = _run("corrupt", "12", work, capsys)
    assert rc == 1 and res[12]["status"] == "FAIL"
    grave = [c for c in res[12]["checks"] if c["grave"]]
    assert len(grave) == 1 and grave[0]["ok"] is False and "difere no char" in grave[0]["measured"]
    assert "FAIL GRAVE" in out


def test_large_scenario_runs_against_the_model_with_smaller_size(work, capsys):
    rc, res, out = _run("ideal", "14", work, capsys, ["--large", "--large-lines", "150"])
    assert rc == 0 and res[14]["status"] == "PASS"
    rc, res, out = _run("ideal", "14", work, capsys)                          # sem --large: SKIP, nao falha
    assert rc == 0 and res[14]["status"] == "SKIP"
