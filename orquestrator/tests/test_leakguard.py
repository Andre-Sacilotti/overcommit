"""Guarda de tool call vazada (orq/leakguard.py). Rodar: python3 -m pytest -q tests/test_leakguard.py"""
import json
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from orq import leakguard as lg  # noqa: E402
from test_scheduler import Env  # noqa: E402

LEAKY = Path(__file__).resolve().parent / "fake_leaky_backend.py"
TOOLS = [
    {"type": "function", "function": {"name": "shell", "parameters": {
        "type": "object", "properties": {"command": {"type": "string"}, "timeout": {"type": "integer"}},
        "required": ["command"]}}},
    {"type": "function", "function": {"name": "read", "parameters": {"type": "object", "properties": {}}}},
]


# ---------- funcoes puras ----------

def test_rescue_coerces_types_and_strips_newlines():
    calls = lg.rescue("<tool_call>\n<function=shell>\n<parameter=command>\nls -la\n</parameter>\n"
                      "<parameter=timeout>30</parameter>\n</function>\n</tool_call>", TOOLS)
    assert [c["function"]["name"] for c in calls] == ["shell"]
    assert json.loads(calls[0]["function"]["arguments"]) == {"command": "ls -la", "timeout": 30}


def test_rescue_rejects_unknown_name_and_missing_required():
    assert lg.rescue("<function=ash><parameter=command>x</parameter></function>", TOOLS) == []
    assert lg.rescue("<function=shell><parameter=timeout>3</parameter></function>", TOOLS) == []
    assert lg.rescue("<function=SHELL><parameter=command>x</parameter></function>", TOOLS)[0]["function"]["name"] == "shell"


def test_nudge_names_the_bad_tool_and_lists_the_real_ones():
    msg = lg.nudge("<function=ash><parameter=command>x</parameter></function>", TOOLS)
    assert "'ash'" in msg and "shell" in msg and "read" in msg


def test_content_hold_never_emits_half_a_marker():
    h = lg.ContentHold()
    out = [h.push(p) for p in ("ola <tool", "_ca", "ll>\n<function=x>")]
    assert "".join(out) == "ola " and h.leak and h.pending.startswith("<tool_call>")
    h2 = lg.ContentHold()
    got = h2.push("a <b") + h2.push("ola") + h2.release()
    assert got == "a <bola" and not h2.leak


# ---------- integracao: scheduler isolado + backend falso ----------

@pytest.fixture
def lenv(tmp_path):
    e = Env(tmp_path, model_extra={"coder": {
        "cmd": [sys.executable, str(LEAKY), "--port", "{port}", "--name", "{name}", "--log", str(tmp_path / "leaky.log")],
        "leak_retries": 2}})
    e.bodies = tmp_path / "leaky.log.bodies"
    yield e
    e.close()


def attempts(env, xid):
    if not env.bodies.exists():
        return []
    rows = [json.loads(line) for line in env.bodies.read_text().splitlines()]
    return [r for r in rows if r["x_id"] == xid]


def ask(env, seq, stream=True, tools=True, model="coder", tool_list=None):
    xid = uuid.uuid4().hex
    body = {"model": model, "messages": [{"role": "user", "content": "oi"}], "stream": stream,
            "x_seq": seq, "x_id": xid}
    if tools:
        body["tools"] = tool_list or TOOLS
    out = {"xid": xid, "content": "", "reasoning": "", "calls": [], "finish": None, "t": {}, "done": False}
    t0 = time.time()
    if not stream:
        d = httpx.post(env.base + "/v1/chat/completions", json=body, timeout=60).json()
        m = d["choices"][0]["message"]
        out.update(content=m.get("content") or "", finish=d["choices"][0]["finish_reason"],
                   calls=[(c["function"]["name"], json.loads(c["function"]["arguments"])) for c in m.get("tool_calls") or []])
        return out
    with httpx.stream("POST", env.base + "/v1/chat/completions", json=body, timeout=60) as r:
        for line in r.iter_lines():
            if not line.startswith("data:") or "[DONE]" in line:
                out["done"] |= "[DONE]" in line
                continue
            for ch in json.loads(line[5:]).get("choices") or []:
                dl, now = ch.get("delta") or {}, time.time() - t0
                if dl.get("reasoning_content"):
                    out["reasoning"] += dl["reasoning_content"]
                    out["t"].setdefault("reasoning", now)
                if dl.get("content"):
                    out["content"] += dl["content"]
                    out["t"].setdefault("content_first", now)
                    out["t"]["content_last"] = now
                for tc in dl.get("tool_calls") or []:
                    out["calls"].append((tc["function"]["name"], json.loads(tc["function"]["arguments"])))
                    out["t"].setdefault("tool_call", now)
                if ch.get("finish_reason"):
                    out["finish"] = ch["finish_reason"]
        out["done"] |= True
    return out


def test_valid_xml_is_rescued_without_a_retry(lenv):
    r = ask(lenv, ["leak_valid"])
    assert r["calls"] == [("shell", {"command": "ls -la", "timeout": 30})]
    assert r["finish"] == "tool_calls" and r["content"] == "" and r["done"]
    assert len(attempts(lenv, r["xid"])) == 1


def test_unknown_tool_is_retried_with_a_corrective_message(lenv):
    r = ask(lenv, ["leak", "good"])
    assert r["calls"] == [("shell", {"command": "pip3 show panda3d"})] and r["finish"] == "tool_calls"
    assert r["content"] == "" and "<function=" not in r["content"]
    rows = attempts(lenv, r["xid"])
    assert [x["attempt"] for x in rows] == [0, 1]
    assert rows[1]["n_msgs"] == rows[0]["n_msgs"] + 2
    assert "<function=ash>" in rows[1]["last"][0]["content"] and rows[1]["last"][0]["role"] == "assistant"
    assert "'ash'" in rows[1]["last"][1]["content"] and "shell" in rows[1]["last"][1]["content"]


def test_reasoning_still_streams_live_while_guarding(lenv):
    r = ask(lenv, ["leak", "good"])
    assert r["t"]["reasoning"] < 0.9 and r["t"]["tool_call"] - r["t"]["reasoning"] > 0.3


def test_gives_up_after_retries_and_returns_the_text_as_before(lenv):
    r = ask(lenv, ["leak"] * 5)
    assert "<function=ash>" in r["content"] and r["calls"] == [] and r["finish"] == "stop" and r["done"]
    assert len(attempts(lenv, r["xid"])) == 3          # 1 original + 2 retries


def test_plain_text_is_not_held_or_retried(lenv):
    r = ask(lenv, ["text"])
    assert r["content"] == "Esta e uma resposta final longa." and r["finish"] == "stop"
    assert r["t"]["content_last"] - r["t"]["content_first"] > 0.6     # chegou aos poucos, nao no fim
    assert len(attempts(lenv, r["xid"])) == 1


def test_lt_that_is_not_a_marker_is_released(lenv):
    r = ask(lenv, ["text_with_lt"])
    assert r["content"] == "se a<b entao x <y> ok <tool nao e tag" and len(attempts(lenv, r["xid"])) == 1


def test_prose_before_the_leak_survives_and_the_xml_is_rescued(lenv):
    r = ask(lenv, ["prose_leak"])
    assert r["content"] == "Vou rodar um comando.\n" and r["calls"][0][0] == "shell" and r["finish"] == "tool_calls"
    assert "<" not in r["content"]


def test_requests_without_tools_are_untouched(lenv):
    r = ask(lenv, ["leak"], tools=False)
    assert "<function=ash>" in r["content"] and len(attempts(lenv, r["xid"])) == 1


def test_non_stream_rescue_retry_and_exhaustion(lenv):
    r = ask(lenv, ["leak_valid"], stream=False)
    assert r["calls"] == [("shell", {"command": "ls -la", "timeout": 30})] and r["finish"] == "tool_calls"
    r = ask(lenv, ["leak", "good"], stream=False)
    assert r["calls"] == [("shell", {"command": "pip3 show panda3d"})] and len(attempts(lenv, r["xid"])) == 2
    r = ask(lenv, ["leak"] * 5, stream=False)
    assert "<function=ash>" in r["content"] and r["calls"] == [] and len(attempts(lenv, r["xid"])) == 3


def test_events_are_logged_for_the_dashboard(lenv):
    ask(lenv, ["leak_valid"])
    ask(lenv, ["leak", "good"])
    ask(lenv, ["leak"] * 5)
    events = [json.loads(line) for line in (Path(lenv.tmp) / "state" / "events.jsonl").read_text().splitlines()]
    actions = [e["action"] for e in events if e.get("event") == "leak_guard"]
    assert actions.count("rescued") == 1 and actions.count("retry") == 1 + 2 and actions.count("exhausted") == 1


def test_disabled_by_default(tmp_path):
    e = Env(tmp_path, model_extra={"coder": {
        "cmd": [sys.executable, str(LEAKY), "--port", "{port}", "--name", "{name}", "--log", str(tmp_path / "l.log")]}})
    try:
        r = ask(e, ["leak_valid"])
        assert "<function=shell>" in r["content"] and r["calls"] == []
    finally:
        e.close()


# ---------- Miro (researcher): tool inexistente no formato <use_mcp_tool> ----------

MIRO_TOOLS = [
    {"type": "function", "function": {"name": "websearch", "parameters": {
        "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "bash", "parameters": {
        "type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
]
MIRO_UNKNOWN_TEXT = ('<use_mcp_tool>\n<server_name>opencode</server_name>\n<tool_name>models</tool_name>\n'
                     '<arguments>\n{"query": "reinforcement learning"}\n</tool_call>')


def test_miro_nudge_names_the_bad_tool_and_the_format():
    msg = lg.miro_nudge(MIRO_UNKNOWN_TEXT, MIRO_TOOLS)
    assert "'models'" in msg and "websearch" in msg and "bash" in msg and "<tool_call>" in msg
    # tool existente mas bloco quebrado: mensagem generica, sem acusar nome
    assert "'websearch'" not in lg.miro_nudge("<use_mcp_tool><tool_name>websearch</tool_name>", MIRO_TOOLS)
    assert "'models'" in lg.miro_nudge('<tool_call>{"name": "models", "arguments": {}}</tool_call>', MIRO_TOOLS)


def test_has_leak_with_miro_markers():
    assert lg.has_leak(MIRO_UNKNOWN_TEXT, lg.MIRO_MARKERS) and not lg.has_leak(MIRO_UNKNOWN_TEXT)
    assert not lg.has_leak("resposta normal", lg.MIRO_MARKERS)


@pytest.fixture
def menv(tmp_path):
    e = Env(tmp_path, model_extra={"researcher": {
        "cmd": [sys.executable, str(LEAKY), "--port", "{port}", "--name", "{name}", "--log", str(tmp_path / "leaky.log")],
        "tool_call_format": "miro", "leak_retries": 2}})
    e.bodies = tmp_path / "leaky.log.bodies"
    yield e
    e.close()


@pytest.mark.parametrize("stream", [False, True])
def test_miro_unknown_tool_is_retried_with_the_real_tool_list(menv, stream):
    r = ask(menv, ["miro_unknown", "miro_good"], stream=stream, model="researcher", tool_list=MIRO_TOOLS)
    assert [c[0] for c in r["calls"]] == ["websearch"] and r["finish"] == "tool_calls"
    assert "<use_mcp_tool>" not in r["content"]
    rows = attempts(menv, r["xid"])
    assert [x["attempt"] for x in rows] == [0, 1]
    assert rows[1]["n_msgs"] == rows[0]["n_msgs"] + 2
    assert rows[1]["last"][0]["role"] == "assistant" and "models" in rows[1]["last"][0]["content"]
    assert "'models'" in rows[1]["last"][1]["content"] and "websearch" in rows[1]["last"][1]["content"]


def test_miro_retry_can_end_in_a_plain_answer(menv):
    r = ask(menv, ["miro_unknown", "miro_final"], stream=False, model="researcher", tool_list=MIRO_TOOLS)
    assert r["calls"] == [] and r["finish"] == "stop" and r["content"].startswith("Resumo final")


def test_miro_gives_up_after_retries_and_returns_the_text_as_before(menv):
    r = ask(menv, ["miro_unknown"] * 5, stream=False, model="researcher", tool_list=MIRO_TOOLS)
    assert "<tool_name>models</tool_name>" in r["content"] and r["calls"] == [] and r["finish"] == "stop"
    assert len(attempts(menv, r["xid"])) == 3          # 1 original + 2 retries


def test_miro_wrong_closing_tag_is_rescued_without_a_retry(menv):
    r = ask(menv, ["miro_wrong_closer"], stream=False, model="researcher", tool_list=MIRO_TOOLS)
    assert r["calls"] == [("websearch", {"query": "reinforcement learning"})] and r["finish"] == "tool_calls"
    assert len(attempts(menv, r["xid"])) == 1


def test_miro_plain_answer_is_never_retried(menv):
    r = ask(menv, ["miro_final"], stream=False, model="researcher", tool_list=MIRO_TOOLS)
    assert r["content"].startswith("Resumo final") and len(attempts(menv, r["xid"])) == 1


# ---------- GLM-5.3 no Maya (coder-glm): `leak_format: glm` ----------

GLM_TOOLS = TOOLS
# os mesmos textos do fake_leaky_backend.py (importar o backend roda o argparse dele)
GLM_ARGS = ('<tool_call>shell</arg_value><arg_key>command</arg_key><arg_value>pwd && ls && echo "---" && '
            'ls runs/ 2>/dev/null | head -20</arg_value></tool_call>')
GLM_CALL = ('<tool_call>shell({"command":"RB_DATA=\\"${RB_DATA:-data/items.jsonl}\\" python -m rb.session next '
            '--run \\"${RB_RUN:-runs/opencode-session.jsonl}\\""})')
GLM_PROSE = ("O template do GLM envolve cada chamada em `<tool_call>` e fecha com `</tool_call>`; "
             "os argumentos vao em pares de chave e valor, um por parametro, sem JSON.")
GLM_ARGS_CMD = 'pwd && ls && echo "---" && ls runs/ 2>/dev/null | head -20'
GLM_CALL_CMD = ('RB_DATA="${RB_DATA:-data/items.jsonl}" python -m rb.session next '
                '--run "${RB_RUN:-runs/opencode-session.jsonl}"')


def _calls(text):
    return [(c["function"]["name"], json.loads(c["function"]["arguments"])) for c in lg.rescue_glm(text, GLM_TOOLS)]


def test_glm_rescues_the_two_real_leaks_of_27_11():
    assert _calls(GLM_ARGS) == [("shell", {"command": GLM_ARGS_CMD})]
    assert _calls(GLM_CALL) == [("shell", {"command": GLM_CALL_CMD})]


def test_glm_rescue_native_json_and_typed_values():
    assert _calls("<tool_call>shell<arg_key>command</arg_key><arg_value>ls</arg_value>"
                  "<arg_key>timeout</arg_key><arg_value>30</arg_value></tool_call>") == \
        [("shell", {"command": "ls", "timeout": 30})]
    assert _calls('<tool_call>{"name": "shell", "arguments": "{\\"command\\": \\"ls\\"}"}</tool_call>') == \
        [("shell", {"command": "ls"})]
    assert _calls('<tool_call>functions.SHELL({"command": "ls"})') == [("shell", {"command": "ls"})]


def test_glm_rescue_refuses_unknown_missing_and_partial():
    assert _calls("<tool_call>ash<arg_key>command</arg_key><arg_value>ls</arg_value></tool_call>") == []
    assert _calls("<tool_call>shell<arg_key>timeout</arg_key><arg_value>3</arg_value></tool_call>") == []
    assert _calls("<tool_call>shell</tool_call>") == []
    # tudo ou nada: um bloco ilegivel derruba o resgate (refaz em vez de rodar so metade)
    assert _calls('<tool_call>shell({"command": "ls"})</tool_call><tool_call>ash()</tool_call>') == []


def test_glm_verdict_tells_a_call_from_a_quoted_tag():
    for text in ("<tool_call>shell({", "<tool_call>ash<arg_key>", "<tool_call>{\"name\"", "<arg_key>command</arg_key>",
                 "<tool_call>shell</tool_call>", "<tool_call>\n<function=shell>"):
        assert lg.glm_call_verdict(text, True, GLM_TOOLS), text
    for text in ("<tool_call>` para chamar", "<tool_call> e </tool_call> delimitam", "<tool_call> is the token"):
        assert not lg.glm_call_verdict(text, True, GLM_TOOLS), text
    # cortado no fim do stream logo depois do nome de uma tool real: e chamada
    assert lg.glm_call_verdict("<tool_call>shell", True, GLM_TOOLS)
    assert not lg.glm_call_verdict("<tool_call>talvez", True, GLM_TOOLS)


def test_glm_nudge_names_the_bad_tool_or_shows_the_native_format():
    assert "'ash'" in lg.glm_nudge("<tool_call>ash<arg_key>command</arg_key>", GLM_TOOLS)
    msg = lg.glm_nudge("<tool_call>shell([1, 2])", GLM_TOOLS)
    assert "<tool_call>shell<arg_key>command</arg_key><arg_value>...</arg_value></tool_call>" in msg
    assert "shell" in msg and "read" in msg


def test_glm_hold_releases_a_quoted_tag_and_keeps_scanning():
    text = ("Use `<tool_call>` para chamar uma tool; o resto da explicacao segue aqui por varias palavras. "
            "Depois: <tool_call>shell({\"command\": \"ls\"})")
    h = lg.ContentHold(lg.GLM_MARKERS, lg.glm_call_verdict, GLM_TOOLS)
    out = "".join(h.push(text[i:i + 7]) for i in range(0, len(text), 7)) + h.finish()
    assert out == text[:text.index("<tool_call>shell")] and h.leak and h.confirmed
    assert h.pending.startswith("<tool_call>shell(")


def test_unknown_leak_format_is_rejected(tmp_path):
    import scheduler  # noqa: E402
    cfg = tmp_path / "c.yaml"
    cfg.write_text(json.dumps({"models": {"x": {"cmd": ["true"], "port": 1, "leak_format": "xml"}}}))
    with pytest.raises(SystemExit, match="leak_format"):
        scheduler.load_config(str(cfg))


@pytest.fixture
def genv(tmp_path):
    e = Env(tmp_path, model_extra={"coder": {
        "cmd": [sys.executable, str(LEAKY), "--port", "{port}", "--name", "{name}", "--log", str(tmp_path / "leaky.log")],
        "leak_retries": 2, "leak_format": "glm"}})
    e.bodies = tmp_path / "leaky.log.bodies"
    yield e
    e.close()


@pytest.mark.parametrize("stream", [True, False])
def test_glm_real_leaks_are_rescued_without_a_retry(genv, stream):
    r = ask(genv, ["glm_args"], stream=stream)
    assert r["calls"] == [("shell", {"command": GLM_ARGS_CMD})] and r["finish"] == "tool_calls"
    assert "<" not in r["content"] and len(attempts(genv, r["xid"])) == 1
    r = ask(genv, ["glm_call"], stream=stream)
    assert r["calls"] == [("shell", {"command": GLM_CALL_CMD})] and r["finish"] == "tool_calls"
    assert r["content"].strip() == "Vou continuar." and len(attempts(genv, r["xid"])) == 1


@pytest.mark.parametrize("stream", [True, False])
def test_glm_unknown_tool_is_retried_with_the_glm_nudge(genv, stream):
    r = ask(genv, ["glm_unknown", "good"], stream=stream)
    assert r["calls"] == [("shell", {"command": "pip3 show panda3d"})] and r["finish"] == "tool_calls"
    rows = attempts(genv, r["xid"])
    assert [x["attempt"] for x in rows] == [0, 1]
    assert "<tool_call>ash" in rows[1]["last"][0]["content"] and "'ash'" in rows[1]["last"][1]["content"]


@pytest.mark.parametrize("stream", [True, False])
def test_glm_quoted_tag_is_plain_text_and_never_retried(genv, stream):
    r = ask(genv, ["glm_prose"], stream=stream)
    assert r["content"] == GLM_PROSE and r["calls"] == [] and r["finish"] == "stop"
    assert len(attempts(genv, r["xid"])) == 1
    if stream:   # so ~80 caracteres ficam retidos para o veredito: o resto chega aos poucos
        assert r["t"]["content_last"] - r["t"]["content_first"] > 0.5


def test_glm_gives_up_after_retries_and_returns_the_text_as_before(genv):
    r = ask(genv, ["glm_unknown"] * 5)
    assert "<tool_call>ash" in r["content"] and r["calls"] == [] and r["finish"] == "stop" and r["done"]
    assert len(attempts(genv, r["xid"])) == 3


def test_qwen_profile_unchanged_by_the_glm_markers(lenv):
    # o perfil padrao (qwen) segue igual: `<tool_call>` sem `<function=` nao e resgatado; refaz 2x e devolve o texto
    r = ask(lenv, ["glm_unknown"])
    assert r["calls"] == []
    assert len(attempts(lenv, r["xid"])) == 3 and "<tool_call>ash" in r["content"]
