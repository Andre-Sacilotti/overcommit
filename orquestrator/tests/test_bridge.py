"""Testes da ponte MCP/herdr sem GPU, Claude ou OpenCode reais."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from bridge.harness import OpenCodeHarness, Prepared
from bridge.herdr import (
    Herdr, HerdrBlocked, HerdrError, HerdrUnavailable, PROMPT_NO_WAIT_TIMEOUT_S,
)
from orq.consultants import (
    ConsultBlocked, ConsultDisabled, ConsultError, Consultants,
)

ROOT = Path(__file__).resolve().parent.parent
FAKE_HERDR = Path(__file__).resolve().parent / "fake_herdr.py"


def write_config(tmp: Path, planners: dict, chain: list[str], keep_open_s: int = 0) -> Path:
    cfg = {
        "state_dir": str(tmp / "state"),
        "listen": {"host": "127.0.0.1", "port": 9},
        "consultants": {
            "chain": chain,
            "timeout_s": 30,
            "keep_open_s": keep_open_s,
            "herdr_session": "orq",
            "planners": planners,
        },
    }
    p = tmp / "config.yaml"
    p.write_text(yaml.safe_dump(cfg))
    return p


@pytest.fixture
def fake_env(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "herdr"
    fake.symlink_to(FAKE_HERDR)
    FAKE_HERDR.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "herdr-state"
    state.mkdir()
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FAKE_HERDR_STATE", str(state))
    monkeypatch.setenv("FAKE_HERDR_LOG", str(tmp_path / "herdr-calls.jsonl"))
    monkeypatch.delenv("HERDR_SOCKET_PATH", raising=False)
    monkeypatch.delenv("HERDR_SESSION", raising=False)
    monkeypatch.delenv("HERDR_WORKSPACE_ID", raising=False)
    return tmp_path


CLAUDE_OK = {"harness": "claude", "model": "claude-sonnet-5-5",
             "effort": "max", "enabled": True}
LOCAL = {"harness": "local", "model": "planner", "enabled": True}


def test_claude_flow_with_fake_herdr(fake_env):
    cfg = write_config(fake_env, {"claude-test": CLAUDE_OK}, ["claude-test"])
    m = Consultants(cfg)
    try:
        res = m.consult_planner("Liste 3 passos para melhorar o cache",
                                consultant="claude-test", cwd=str(fake_env))
        assert res["status"] == "done"
        assert "RESPOSTA FALSA" in res["text"]
        assert res["prompt_tokens"] == 10 and res["completion_tokens"] == 5
        rec = m.store.get_consult(res["consult_id"])
        assert rec["status"] == "done"
        assert rec["transcript_path"].endswith(".jsonl")
        calls = [json.loads(line) for line in
                 (fake_env / "herdr-calls.jsonl").read_text().splitlines()]
        flat = [" ".join(c[:2]) for c in calls]
        assert "workspace create" in flat
        assert "agent start" in flat
        assert "agent prompt" in flat
        assert "workspace close" in flat
    finally:
        m.close_all()


def test_blocked_keeps_session_and_close_works(fake_env):
    cfg = write_config(fake_env, {"claude-test": CLAUDE_OK}, ["claude-test"])
    m = Consultants(cfg)
    try:
        with pytest.raises(ConsultBlocked) as ei:
            m.consult_planner("BLOCK: preciso de aprovacao", consultant="claude-test",
                              cwd=str(fake_env))
        cid = ei.value.consult_id
        assert cid
        rec = m.store.get_consult(cid)
        assert rec["status"] == "blocked"
        assert m.close(cid)["closed"] is True
        assert m.store.get_consult(cid)["status"] == "closed"
    finally:
        m.close_all()


def test_explicit_disabled_refuses(fake_env):
    cfg = write_config(fake_env, {"opus": {"harness": "claude",
                                           "model": "claude-opus-5-5",
                                           "enabled": False}}, ["opus"])
    m = Consultants(cfg)
    try:
        with pytest.raises(ConsultDisabled):
            m.consult_planner("x", consultant="opus", cwd=str(fake_env))
    finally:
        m.close_all()


def test_auto_chain_local_returns_instruction(fake_env):
    cfg = write_config(fake_env, {"local": LOCAL}, ["local"])
    m = Consultants(cfg)
    try:
        res = m.consult_planner("planeje a migracao", consultant="auto",
                                cwd=str(fake_env))
        assert res["status"] == "delegated"
        assert "agent: planner" in res["text"]
        assert "task" in res["text"]
        rec = m.store.get_consult(res["consult_id"])
        assert rec["status"] == "delegated"
    finally:
        m.close_all()


SAMPLE_EXPORT = {
    "info": {
        "id": "ses_test", "agent": "build",
        "model": {"id": "deepseek-v4.1-flash", "providerID": "opencode-go",
                  "variant": "max"},
        "cost": 0,
        "tokens": {"input": 2637, "output": 163, "reasoning": 51,
                   "cache": {"read": 19456, "write": 0}},
        "time": {"created": 1, "updated": 2},
    },
    "messages": [
        {"type": "user", "content": [{"type": "text", "text": "oi"}]},
        {"type": "assistant", "finish": "tool-calls",
         "content": [{"type": "tool", "name": "read"}]},
        {"type": "assistant", "finish": "stop",
         "content": [{"type": "text", "text": "RESPOSTA OPENCODE"}]},
    ],
}


class FakeServer:
    def wait_idle(self, sid, timeout_s=60):
        return True

    def export_session(self, sid):
        return SAMPLE_EXPORT


def test_opencode_extract_from_export(tmp_path):
    prepared = Prepared(harness="opencode", kind="opencode", args=[], env={},
                        session_id="ses_test", server=FakeServer())
    ans = OpenCodeHarness(tmp_path).read_answer(prepared)
    assert ans.text == "RESPOSTA OPENCODE"
    assert ans.model == "opencode-go/deepseek-v4.1-flash#max"
    assert ans.prompt_tokens == 2637 and ans.completion_tokens == 163
    assert ans.cache_read_tokens == 19456


def test_herdr_unavailable(fake_env):
    h = Herdr(bin_path=str(fake_env / "nao-existe"))
    with pytest.raises(HerdrUnavailable):
        h.agent_list()


def test_herdr_down_marks_ledger_error(fake_env):
    cfg = write_config(fake_env, {"claude-test": CLAUDE_OK}, ["claude-test"])
    m = Consultants(cfg)
    m.herdr.bin = str(fake_env / "herdr-ausente")
    try:
        with pytest.raises(ConsultError) as ei:
            m.consult_planner("x", consultant="claude-test", cwd=str(fake_env))
        cid = ei.value.consult_id
        rec = m.store.get_consult(cid)
        assert rec["status"] == "error"
        assert "herdr" in (rec["error"] or "").lower()
        assert "herdr start" in (rec["error"] or "") or "nao encontrado" in (rec["error"] or "").lower()
    finally:
        m.close_all()


def test_herdr_error_classification(fake_env):
    h = Herdr(bin_path=str(fake_env / "herdr"))
    e = h._error_from("1", "", "connection refused")
    assert isinstance(e, HerdrUnavailable)
    e = h._error_from("1", '{"error":{"code":"herdr_error",'
                      '"message":"agent is not running"}}', "")
    assert isinstance(e, HerdrError) and not isinstance(e, HerdrUnavailable)
    e = h._error_from("1", '{"error":{"code":"agent_blocked",'
                      '"message":"approval required"}}', "")
    assert isinstance(e, HerdrBlocked)
    e = h._error_from("1", '{"error":{"code":"server_not_running",'
                      '"message":"no herdr server"}}', "")
    assert isinstance(e, HerdrUnavailable)


def test_herdr_prompt_no_wait_uses_short_timeout(fake_env):
    h = Herdr(bin_path=str(fake_env / "herdr"))
    seen = {}

    def fake_run_json(argv, timeout=60.0):
        seen["argv"], seen["timeout"] = argv, timeout
        return {"result": {"agent": {"agent_status": "working"}}}

    h.run_json = fake_run_json
    h.agent_prompt("alvo", "texto", wait=False)
    assert seen["timeout"] == PROMPT_NO_WAIT_TIMEOUT_S
    assert "--wait" not in seen["argv"]
    h.agent_prompt("alvo", "texto", wait=True, timeout_ms=1000)
    assert seen["timeout"] == 21.0
    assert "--wait" in seen["argv"]


def test_mcp_protocol(fake_env):
    cfg = write_config(fake_env, {"local": LOCAL}, ["local"])
    env = os.environ.copy()
    p = subprocess.Popen(
        [sys.executable, str(ROOT / "bridge" / "mcp_server.py"),
         "--config", str(cfg), "--state-dir", str(fake_env / "state")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env)
    try:
        def send(obj):
            p.stdin.write(json.dumps(obj) + "\n")
            p.stdin.flush()

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                         "clientInfo": {"name": "test", "version": "0"}}})
        send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": "consultants_status", "arguments": {}}})
        r1 = json.loads(p.stdout.readline())
        r2 = json.loads(p.stdout.readline())
        r3 = json.loads(p.stdout.readline())
        assert r1["result"]["serverInfo"]["name"] == "orq-bridge"
        assert r1["result"]["protocolVersion"] == "2025-06-18"
        assert {t["name"] for t in r2["result"]["tools"]} == {
            "consult_planner", "adversarial_review", "consult_followup",
            "consult_close", "consultants_status"}
        assert r3["result"]["isError"] is False
        assert "consultants" in r3["result"]["content"][0]["text"]
    finally:
        p.stdin.close()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
        err = p.stderr.read()
        assert "Traceback" not in err, err


def test_guard_no_headless_commands():
    files = [ROOT / "bridge" / "harness.py", ROOT / "orq" / "consultants.py",
             ROOT / "bin" / "orq", ROOT / "bin" / "orq-bridge"]
    for path in files:
        src = path.read_text(encoding="utf-8")
        assert '"--print"' not in src, path
        assert '"-p"' not in src, path
        assert '"--dangerously-skip-permissions"' not in src, path
        assert '"--auto"' not in src, path
        assert '["run"' not in src and "['run'" not in src, path
