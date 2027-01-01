"""Espelho do modo persistente: store + POST/GET /api/persistent (sem GPU, sem opencode)."""
from __future__ import annotations

import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from orq.persistent_api import register_persistent_api
from orq.store import Store


def payload(**over):
    now = time.time()
    rec = {
        "run_id": "pr_abc123",
        "session_hash": "a1b2c3d4",
        "provider": "local",
        "model": "Qwen4-35B-A3B (UD-Q2_K_XL 262K int8)",
        "agent": "build",
        "objective": "corrigir o teste que falha",
        "state": "active",
        "reason": "activated",
        "duration_s": 86400.0,
        "started_ts": now,
        "deadline_ts": now + 86400.0,
        "ended_ts": None,
        "updated_ts": now,
        "steps": 3,
        "attempts": 1,
        "wrapup": False,
        "notes": [{"at": now, "text": "tentativa 1 falhou no assert X"}],
        "results": [
            {"at": now, "kind": "attempt", "text": "resultado parcial", "tools": ["shell", "read"]},
            {"at": now, "kind": "done", "text": "feito", "evidence": "pytest ok"},
        ],
        "last_error": None,
    }
    rec.update(over)
    return rec


def make_api(tmp_path):
    store = Store(tmp_path / "orq.db")
    app = FastAPI()
    app.state.store = store
    register_persistent_api(app, {})
    return TestClient(app, base_url="http://127.0.0.1"), store


def test_store_upsert_parse_e_ordem(tmp_path):
    store = Store(tmp_path / "orq.db")
    try:
        now = time.time()
        store.upsert_persistent({
            "run_id": "pr_old", "session_hash": "11112222", "state": "done", "reason": "satisfied",
            "started_ts": now - 100, "updated_ts": now - 50, "ended_ts": now - 50,
            "notes_json": "[]", "results_json": "[]", "wrapup": 0,
        })
        store.upsert_persistent({
            "run_id": "pr_act", "session_hash": "33334444", "state": "active", "reason": "updated",
            "started_ts": now, "updated_ts": now - 10, "notes_json": '[{"at":1,"text":"nota"}]',
            "results_json": '[{"at":1,"kind":"attempt","text":"parcial"}]', "wrapup": 1,
            "duration_s": 3600.0, "steps": 4, "attempts": 2, "objective": "obj",
        })
        rows = store.list_persistent()
        assert [r["run_id"] for r in rows] == ["pr_act", "pr_old"]          # ativo primeiro
        act = rows[0]
        assert act["notes"] == [{"at": 1, "text": "nota"}]
        assert act["results"] == [{"at": 1, "kind": "attempt", "text": "parcial"}]
        assert act["wrapup"] is True and act["steps"] == 4 and act["objective"] == "obj"
        assert "notes_json" not in act and "results_json" not in act
        # upsert atualiza a mesma linha (inclusive apagando conteudo quando vem vazio)
        store.upsert_persistent({
            "run_id": "pr_act", "session_hash": "33334444", "state": "incomplete",
            "reason": "reasoning_deadline_exceeded", "started_ts": now, "updated_ts": now,
            "ended_ts": now, "notes_json": "[]", "results_json": "[]", "wrapup": 0,
        })
        again = store.get_persistent("pr_act")
        assert again["state"] == "incomplete" and again["notes"] == [] and again["results"] == []
        assert store.get_persistent("nao_existe") is None
        # poda do historico antigo nao apaga run ativo
        store.upsert_persistent({
            "run_id": "pr_act2", "session_hash": "55556666", "state": "active",
            "started_ts": now - 100, "updated_ts": now - 50, "notes_json": "[]", "results_json": "[]",
        })
        store.purge(samples_before=now + 1, history_before=now - 40)
        ids = {r["run_id"] for r in store.list_persistent()}
        assert "pr_old" not in ids and "pr_act2" in ids and "pr_act" in ids   # incomplete recente fica
    finally:
        store.close()


def test_api_upsert_e_leitura(tmp_path):
    c, store = make_api(tmp_path)
    try:
        r = c.post("/api/persistent/upsert", json=payload())
        assert r.status_code == 200 and r.json() == {"ok": True, "run_id": "pr_abc123"}
        r = c.get("/api/persistent")
        assert r.status_code == 200
        rows = r.json()["persistent"]
        assert len(rows) == 1
        row = rows[0]
        assert row["run_id"] == "pr_abc123" and row["session_hash"] == "a1b2c3d4"
        assert row["objective"] == "corrigir o teste que falha"
        assert row["notes"][0]["text"] == "tentativa 1 falhou no assert X"
        assert [x["kind"] for x in row["results"]] == ["attempt", "done"]
        assert row["results"][0]["tools"] == ["shell", "read"]
        assert row["results"][1]["evidence"] == "pytest ok"
        assert row["wrapup"] is False and row["steps"] == 3 and row["attempts"] == 1
        # transicao para done no mesmo run
        now = time.time()
        r = c.post("/api/persistent/upsert", json=payload(
            state="done", reason="satisfied", updated_ts=now, ended_ts=now,
            results=[{"at": now, "kind": "done", "text": "concluido", "evidence": "ok"}],
        ))
        assert r.status_code == 200
        row = c.get("/api/persistent").json()["persistent"][0]
        assert row["state"] == "done" and row["ended_ts"] == now
        assert [x["text"] for x in row["results"]] == ["concluido"]
        # segundo run na mesma sessao aparece separado, ativo primeiro
        c.post("/api/persistent/upsert", json=payload(run_id="pr_other", state="active", updated_ts=now + 1))
        ids = [x["run_id"] for x in c.get("/api/persistent").json()["persistent"]]
        assert ids == ["pr_other", "pr_abc123"]
        assert len(c.get("/api/persistent?limit=1").json()["persistent"]) == 1
        assert c.get("/api/persistent?limit=0").json()["persistent"]
    finally:
        store.close()


def test_api_recusa_entradas_invalidas(tmp_path):
    c, store = make_api(tmp_path)
    try:
        bads = [
            {"state": "active"},                                            # sem run_id
            payload(run_id="../x"),                                         # run_id invalido
            payload(run_id="x" * 65),
            payload(session_hash="XYZ"),                                    # hash invalido
            payload(state="paused"),                                        # estado invalido
            payload(started_ts=None),                                       # sem started_ts
            payload(deadline_ts="amanha"),                                  # numero invalido
            payload(deadline_ts=True),
            payload(duration_s=-1),
            payload(steps="3"),
            payload(notes="nao e lista"),
            payload(notes=[{"text": 7}]),
            payload(notes=[{"text": "x" * 6001}]),
            payload(results=[{"at": 1, "kind": "attempt", "text": "x", "tools": ["a"] * 40}]),
            payload(results=[{"at": 1, "kind": "attempt", "text": "x" * 8001}]),
            payload(objective="x" * 12001),
            payload(last_error="x" * 2001),
            payload(wrapup="sim"),
        ]
        for bad in bads:
            r = c.post("/api/persistent/upsert", json=bad)
            assert r.status_code == 400, (bad.get("run_id"), r.text)
            assert r.json()["error"]["type"] == "persistent_error"
        assert c.post("/api/persistent/upsert", content=b"{").status_code == 400
        assert c.post("/api/persistent/upsert", json=[1, 2]).status_code == 400
        huge = payload(objective="x") | {"objective": "x" * 300_000}
        assert c.post("/api/persistent/upsert", json=huge).status_code == 400
        # POST de fora do loopback e recusado
        r = c.post("/api/persistent/upsert", json=payload(), headers={"Origin": "https://evil.example"})
        assert r.status_code == 403
        assert store.list_persistent() == []
    finally:
        store.close()


def test_api_aceita_campos_opcionais_e_limites(tmp_path):
    c, store = make_api(tmp_path)
    try:
        rec = {
            "run_id": "pr_min", "session_hash": "abcdef01", "state": "active",
            "started_ts": 100.0, "objective": "",
        }
        r = c.post("/api/persistent/upsert", json=rec)
        assert r.status_code == 200
        row = c.get("/api/persistent").json()["persistent"][0]
        assert row["state"] == "active" and row["notes"] == [] and row["results"] == []
        assert row["provider"] is None and row["steps"] == 0 and row["wrapup"] is False
        # strings nos limites passam
        r = c.post("/api/persistent/upsert", json=payload(
            objective="x" * 12000,
            notes=[{"at": 1, "text": "n" * 6000}],
            results=[{"at": 1, "kind": "attempt", "text": "r" * 8000, "tools": ["t" * 99]}],
        ))
        assert r.status_code == 200
    finally:
        store.close()
