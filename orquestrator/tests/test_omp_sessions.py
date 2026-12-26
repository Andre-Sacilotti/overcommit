"""Testes da leitura somente leitura das sessoes do omp."""
import json
import sqlite3
from pathlib import Path

import pytest

from orq.omp_sessions import list_sessions, session_detail


def make_session(tmp: Path) -> Path:
    sessions = tmp / "sessions" / "-fake"
    sessions.mkdir(parents=True)
    p = sessions / "2026-01-01T00-00-00-000Z_test.jsonl"
    entries = [
        {"type": "session", "id": "s1", "cwd": "/tmp/proj", "title": "Sessao teste",
         "version": "18.0"},
        {"type": "message", "timestamp": 1000, "message": {
            "role": "user", "content": [{"type": "text", "text": "pergunta"}]}},
        {"type": "model_change", "timestamp": 1100, "model": "local/orchestrator"},
        {"type": "message", "timestamp": 1200, "message": {
            "role": "assistant", "model": "srv-orchestrator", "provider": "local",
            "content": [
                {"type": "thinking", "thinking": "pensando"},
                {"type": "text", "text": "resposta"},
                {"type": "toolCall", "name": "read", "arguments": "{'path':'x'}",
                 "intent": "ler x"},
            ],
            "usage": {"input": 10, "output": 2}}},
    ]
    p.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return p


def make_stats(tmp: Path, session_path: Path) -> Path:
    stats = tmp / "stats.db"
    con = sqlite3.connect(stats)
    con.execute("""CREATE TABLE session_rollup (
        session_file TEXT, requests INTEGER, started_at REAL, ended_at REAL,
        total_tokens INTEGER, cost_total REAL, models TEXT, tool_calls INTEGER)""")
    con.execute("INSERT INTO session_rollup VALUES (?,?,?,?,?,?,?,?)",
                (str(session_path), 3, 1000.0, 1300.0, 12345, 0.0,
                 "srv-orchestrator", 2))
    con.commit()
    con.close()
    return stats


def test_list_and_detail(tmp_path):
    p = make_session(tmp_path)
    stats = make_stats(tmp_path, p)
    rows = list_sessions(stats_db=str(stats), sessions_dir=str(tmp_path / "sessions"))
    assert len(rows) == 1
    r = rows[0]
    assert r["title"] == "Sessao teste"
    assert r["requests"] == 3 and r["total_tokens"] == 12345
    assert r["models"] == "srv-orchestrator"
    assert r["duration_s"] == 0.3

    d = session_detail(str(p), sessions_dir=str(tmp_path / "sessions"))
    assert d["title"] == "Sessao teste"
    assert d["meta"]["cwd"] == "/tmp/proj"
    roles = [m for m in d["messages"] if m["type"] == "message"]
    assert roles[0]["role"] == "user" and roles[0]["text_chars"] == len("pergunta")
    assert any(m["type"] == "model_change" for m in d["messages"])
    a = [m for m in roles if m["role"] == "assistant"][0]
    assert a["text_chars"] == len("resposta") and a["thinking_chars"] == len("pensando")
    assert a["tools"] == [{"name": "read"}]
    # somente metadados: nenhum texto, raciocinio ou argumento de ferramenta sai da API
    for m in d["messages"]:
        assert "text" not in m and "thinking" not in m
        assert all(set(tool) == {"name"} for tool in m.get("tools", []))
    assert a["model"] == "srv-orchestrator"


def test_session_detail_rejects_outside_path(tmp_path):
    with pytest.raises(ValueError):
        session_detail("/etc/passwd", sessions_dir=str(tmp_path / "sessions"))


def test_list_without_stats(tmp_path):
    assert list_sessions(stats_db=str(tmp_path / "nao-existe.db"),
                         sessions_dir=str(tmp_path / "sessions")) == []
