"""POST /sessions/end: o plugin do opencode avisa que um subagente terminou e o aviso chega ao engine no ar.
Rodar: python3 -m pytest -q tests/test_session_end.py"""
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_scheduler import Env, _events, _wait  # noqa: E402


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.close()


def end(env, **kw):
    return httpx.post(env.base + "/sessions/end", timeout=10, **kw)


def chat(env, model):
    r = httpx.post(env.base + "/v1/chat/completions", timeout=30,
                   json={"model": model, "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 200


def test_the_end_reaches_the_loaded_engine(env):
    assert end(env, json={"session": "ses_sub"}).json() == {"ended": False}        # nada no ar: nem sobe um modelo
    assert httpx.get(env.base + "/status").json()["state"] == "stopped"
    chat(env, "coder")
    assert end(env, json={"session": " ses_sub "}).json() == {"ended": True}
    assert end(env, json={"session": "ses_outra"}).json() == {"ended": False}
    assert _wait(lambda: len([e for e in _events(env) if e["event"] == "session_end"]) == 2)
    ev = [e for e in _events(env) if e["event"] == "session_end"]
    assert [e["ended"] for e in ev] == [True, False] and "ses_sub" not in str(ev)  # (o id nunca vai para o log)


def test_an_engine_without_the_route_is_not_an_error(env):
    chat(env, "planner")
    r = end(env, json={"session": "ses_sub"})
    assert r.status_code == 200 and r.json() == {"ended": False}


def test_what_is_refused(env):
    for bad in ({}, {"session": ""}, {"session": 7}, {"session": "x" * 201}, ["ses_sub"]):
        assert end(env, json=bad).status_code == 400
    assert end(env, content=b"{").status_code == 400
    assert end(env, json={"session": "ses_sub"}, headers={"Origin": "https://example.com"}).status_code == 403
