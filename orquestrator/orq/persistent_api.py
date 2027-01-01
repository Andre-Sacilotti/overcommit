"""Espelho do modo persistente do opencode: POST /api/persistent/upsert e GET /api/persistent.

O plugin `persistent-reasoning` (orquestrator/opencode/plugins/persistent-reasoning) e o dono do run;
aqui fica so a copia para o dashboard acompanhar estado, prazo, diario e resultados intermediarios.
O plugin manda o hash curto da sessao (nunca o id) e, se PERSISTENT_SHARE_CONTENT != 0, o objetivo,
as notas do diario e os resultados parciais. POST so de loopback, como os outros POSTs do dashboard.
"""
from __future__ import annotations

import json
import math
import re
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .api import local_post_ok

MAX_BODY = 256 * 1024
RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SESSION_HASH_RE = re.compile(r"^[0-9a-f]{8,32}$")
STATES = ("active", "done", "incomplete", "stopped")
MAX_OBJECTIVE = 12000
MAX_NOTES = 100
MAX_NOTE_CHARS = 6000
MAX_RESULTS = 60
MAX_RESULT_CHARS = 8000
MAX_EVIDENCE = 4000
MAX_TOOLS = 32
MAX_LAST_ERROR = 2000


def _error(status: int, message: str, kind: str = "persistent_error"):
    return JSONResponse({"error": {"message": message, "type": kind}}, status_code=status)


def _text(obj: dict, key: str, limit: int) -> str | None:
    if key not in obj or obj[key] is None:
        return None
    value = obj[key]
    if not isinstance(value, str):
        raise ValueError(f"{key} deve ser string")
    if len(value) > limit:
        raise ValueError(f"{key} passa de {limit} caracteres")
    return value


def _number(obj: dict, key: str, required: bool = False) -> float | None:
    if key not in obj or obj[key] is None:
        if required:
            raise ValueError(f"{key} e obrigatorio")
        return None
    value = obj[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{key} deve ser numero finito")
    return float(value)


def _count(obj: dict, key: str) -> int:
    if key not in obj or obj[key] is None:
        return 0
    value = obj[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{key} deve ser numero")
    return max(0, int(value))


def _notes(obj: dict) -> list[dict]:
    raw = obj.get("notes")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("notes deve ser lista")
    if len(raw) > MAX_NOTES:
        raise ValueError(f"notes passa de {MAX_NOTES} itens")
    out = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"notes[{i}] deve ser objeto")
        text = _text(item, "text", MAX_NOTE_CHARS) or ""
        at = _number(item, "at")
        out.append({"at": at if at is not None else 0.0, "text": text})
    return out


def _results(obj: dict) -> list[dict]:
    raw = obj.get("results")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("results deve ser lista")
    if len(raw) > MAX_RESULTS:
        raise ValueError(f"results passa de {MAX_RESULTS} itens")
    out = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"results[{i}] deve ser objeto")
        entry = {
            "at": _number(item, "at") or 0.0,
            "kind": (_text(item, "kind", 32) or "attempt"),
            "text": _text(item, "text", MAX_RESULT_CHARS) or "",
        }
        evidence = _text(item, "evidence", MAX_EVIDENCE)
        if evidence:
            entry["evidence"] = evidence
        tools = item.get("tools")
        if tools is not None:
            if not isinstance(tools, list) or len(tools) > MAX_TOOLS or any(not isinstance(t, str) for t in tools):
                raise ValueError(f"results[{i}].tools deve ser lista de ate {MAX_TOOLS} strings")
            if tools:
                entry["tools"] = [t[:100] for t in tools]
        out.append(entry)
    return out


def register_persistent_api(app: FastAPI, cfg: dict):
    def store():
        return getattr(app.state, "store", None)

    @app.get("/api/persistent")
    async def api_persistent(limit: int = 30):
        st = store()
        limit = max(1, min(int(limit), 200))
        return {"persistent": st.list_persistent(limit) if st is not None else []}

    @app.post("/api/persistent/upsert")
    async def api_persistent_upsert(request: Request):
        if not local_post_ok(request):
            return _error(403, "POST so de loopback", "forbidden")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return _error(400, f"corpo passa de {MAX_BODY} bytes")
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            return _error(400, "JSON invalido")
        if not isinstance(body, dict):
            return _error(400, "corpo deve ser um objeto JSON")
        try:
            run_id = body.get("run_id")
            if not isinstance(run_id, str) or not RUN_ID_RE.match(run_id):
                raise ValueError("run_id invalido (use [A-Za-z0-9_-], ate 64)")
            session_hash = body.get("session_hash")
            if not isinstance(session_hash, str) or not SESSION_HASH_RE.match(session_hash):
                raise ValueError("session_hash invalido (8 a 32 hex minusculos)")
            state = body.get("state")
            if state not in STATES:
                raise ValueError(f"state invalido; use {list(STATES)}")
            if "wrapup" in body and body["wrapup"] is not None and not isinstance(body["wrapup"], bool):
                raise ValueError("wrapup deve ser booleano")
            now = time.time()
            duration = _number(body, "duration_s")
            if duration is not None and duration <= 0:
                raise ValueError("duration_s deve ser positivo")
            rec = {
                "run_id": run_id,
                "session_hash": session_hash,
                "provider": _text(body, "provider", 200),
                "model": _text(body, "model", 200),
                "agent": _text(body, "agent", 200),
                "objective": _text(body, "objective", MAX_OBJECTIVE) or "",
                "state": state,
                "reason": _text(body, "reason", 64),
                "duration_s": duration,
                "started_ts": _number(body, "started_ts", required=True),
                "deadline_ts": _number(body, "deadline_ts"),
                "ended_ts": _number(body, "ended_ts"),
                "updated_ts": _number(body, "updated_ts") or now,
                "steps": _count(body, "steps"),
                "attempts": _count(body, "attempts"),
                "wrapup": 1 if body.get("wrapup") is True else 0,
                "notes_json": json.dumps(_notes(body), ensure_ascii=False, separators=(",", ":")),
                "results_json": json.dumps(_results(body), ensure_ascii=False, separators=(",", ":")),
                "last_error": _text(body, "last_error", MAX_LAST_ERROR),
            }
        except ValueError as e:
            return _error(400, str(e))
        st = store()
        if st is None:
            return _error(503, "store indisponivel")
        st.upsert_persistent(rec)
        return {"ok": True, "run_id": run_id}
