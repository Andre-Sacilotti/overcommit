"""Rotas de leitura do dashboard, sessoes do omp e toggles de consultores.

Tudo escuta apenas em loopback (o agendador ja sobe em 127.0.0.1). POSTs checam
Host/Origin para nao serem atingidos por CSRF de um site aberto no navegador.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .omp_sessions import list_sessions, session_detail
from .families import family_list
from .pricing import capacity, electricity, electricity_params, local_prices, max_capacity, simulate_costs
from .telemetry import read_park, tail_lines

WINDOWS = {"15m": 900, "1h": 3600, "24h": 86400, "7d": 604800, "all": None}   # None = desde o primeiro dado
KINDS = ("planner", "reviewer")
CID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
CHAT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CHAT_ROLES = ("user", "assistant", "system")
MAX_CHAT_TITLE = 200
MAX_CHAT_MODEL = 200
MAX_CHAT_CONTENT = 200_000
MAX_CHAT_REASONING = 200_000
MAX_CHAT_ERROR = 10_000
MAX_CHAT_TOOLS = 100
MAX_CHAT_JSON = 20_000

_HERDR_CACHE: dict = {"ts": 0.0, "data": None}
_HERDR_LOCK = threading.Lock()


def local_post_ok(request: Request) -> bool:
    host = request.headers.get("host", "").split(":")[0].strip("[]")
    if host and host not in ("127.0.0.1", "localhost", "::1"):
        return False
    origin = request.headers.get("origin")
    if origin:
        origin_host = origin.split("//", 1)[-1].split("/", 1)[0].split(":")[0].strip("[]")
        if origin_host not in ("127.0.0.1", "localhost", "::1"):
            return False
    return True


def _herdr_state_sync(cfg: dict) -> dict:
    now = time.time()
    with _HERDR_LOCK:
        if _HERDR_CACHE["data"] is not None and now - _HERDR_CACHE["ts"] < 2.0:
            return _HERDR_CACHE["data"]
    session = (cfg.get("consultants") or {}).get("herdr_session") or "orq"
    attach = f"herdr session attach {session}"
    data: dict = {"up": False, "session": session, "attach": attach}
    herdr = shutil.which("herdr") or os.path.expanduser("~/.local/bin/herdr")
    if not Path(herdr).exists():
        data["error"] = "herdr nao instalado em ~/.local/bin/herdr"
    else:
        try:
            r = subprocess.run([herdr, "--session", session, "agent", "list"],
                               capture_output=True, text=True, timeout=3)
            if r.returncode == 0:
                d = json.loads(r.stdout)
                agents = (d.get("result") or {}).get("agents") or []
                data = {"up": True, "session": session, "attach": attach,
                        "agents": [a for a in agents
                                   if str(a.get("name", "")).startswith("orq-")]}
            else:
                data["error"] = (r.stderr or r.stdout).strip()[:500] or "herdr indisponivel"
        except Exception as e:
            data["error"] = repr(e)
    with _HERDR_LOCK:
        _HERDR_CACHE["ts"] = now
        _HERDR_CACHE["data"] = data
    return data


def _consultants_view_sync(cfg: dict, store) -> dict:
    cons = cfg.get("consultants") or {}
    states = {(c["kind"], c["consultant"]): c for c in store.consultants()}
    out: dict = {}
    for kind, key in (("planner", "planners"), ("reviewer", "reviewers")):
        out[key] = {
            cid: {
                "kind": kind,
                "consultant": cid,
                "model": spec.get("model"),
                "harness": spec.get("harness"),
                "effort": spec.get("effort"),
                "enabled": bool(states.get((kind, cid), {}).get(
                    "enabled", int(bool(spec.get("enabled"))))),
                "updated_ts": states.get((kind, cid), {}).get("updated_ts"),
            }
            for cid, spec in (cons.get(key) or {}).items()
        }
    return {"planners": out["planners"], "reviewers": out["reviewers"],
            "chain": cons.get("chain") or [], "herdr": _herdr_state_sync(cfg),
            "recent": store.list_consults(15)}


def register_api(app: FastAPI, cfg: dict):
    state_dir = Path(cfg["state_dir"])

    def sched():
        return app.state.sched

    def store():
        return app.state.store

    def events(lines: int = 30) -> list[str]:
        return tail_lines(state_dir / "events.jsonl", max(1, min(lines, 2000)))

    def snapshot(view: dict, include_timeline: bool = True) -> dict:
        now = time.time()
        st = store()
        out = {
            "ts": now,
            "status": sched().status(),
            "samples": st.latest_samples(),
            "cache": {
                "latest": st.latest_cache_samples(),
                "history": st.cache_samples_since(now - 15 * 60, limit=500),
            },
            "requests": st.recent_requests(20),
            "consultants": view,
            "events": events(20),
            "park": park_block(),
            "persistent": st.list_persistent(30) if st is not None else [],
        }
        if include_timeline:
            out["timeline"] = st.timeline_since(now - 2 * 3600, limit=160)
        return out

    def park_block() -> dict | None:
        """As conversas guardadas do motor (IK2_PARK, lidas do `/park` do worker pelo sampler) mais o que o cache
        poupou: as posicoes trazidas de volta por copia valem um prefill que nao rodou - tempo pela taxa de prefill
        medida do modelo e energia pelo preco de input local (pricing.local_prices: eletricidade medida / tokens
        novos)."""
        live = getattr(sched(), "park_live", None)
        if not live or not live.get("data") or time.time() - float(live.get("ts") or 0) > 30:
            return None
        out = dict(live)
        row = None
        with contextlib.suppress(Exception):
            row = next((r for r in _local_prices_sync()["rows"] if r["model"] == live["model"]), None)
        p = electricity_params(cfg)
        out["rates"] = {
            "prefill_tps": (row or {}).get("prefill_tps"),
            "input_usd_m": (row or {}).get("input"),
            "usd_brl": float(p.get("usd_brl") or 0.0),
        }
        return out

    @app.get("/api/live")
    async def api_live():
        view = await asyncio.to_thread(_consultants_view_sync, cfg, store())
        return snapshot(view)

    prices_cache: list = [0.0, None]       # tabela de precos do local: independe da janela, cache de 2 min

    def _local_prices_sync() -> dict:
        if prices_cache[1] is None or time.time() - prices_cache[0] > 120.0:
            lp = local_prices(store().energy_by_model_phase(), cfg)
            lp["max"] = max_capacity(lp["rows"], store().peak_rates(), 30)
            prices_cache[1] = lp
            prices_cache[0] = time.time()
        return prices_cache[1]

    def _summary_sync(window_s: float | None, family: str = "all") -> dict:
        st = store()
        fams = family_list(cfg, st.seen_models())
        chosen = next((f for f in fams if f["id"] == family), None)
        models = chosen["models"] if chosen else None            # None = todas as arquiteturas
        out = st.summary(window_s, models)
        out["families"] = fams
        out["family"] = chosen["id"] if chosen else "all"
        out["family_models"] = models
        out["local_prices"] = _local_prices_sync()
        out["capacity"] = capacity(out["models"], 30)
        # custo simulado na nuvem (tokens reais x preco de lista) e eletricidade do uso local
        out["cost_sim"] = simulate_costs(st.token_rows(out["since"], models), cfg)
        tot = out["totals"]
        out["electricity"] = electricity(st.gpu_energy(out["since"], models),
                                         (tot.get("prompt_tokens") or 0) + (tot.get("completion_tokens") or 0), cfg)
        return out

    summary_cache: dict[tuple, tuple[float, dict]] = {}   # "all" e 7d integram centenas de milhares de amostras

    @app.get("/api/summary")
    async def api_summary(window: str = "1h", family: str = "all"):
        if window not in WINDOWS:
            return JSONResponse({"error": {"message": f"window invalida; use {list(WINDOWS)}"}},
                                status_code=400)
        key = (window, family)
        hit = summary_cache.get(key)
        if hit and time.time() - hit[0] < 15.0:
            return hit[1]
        out = await asyncio.to_thread(_summary_sync, WINDOWS[window], family)
        if family != "all" and out["family"] == "all":
            return JSONResponse({"error": {"message": f"arquitetura invalida; use all ou "
                                                      f"{[f['id'] for f in out['families']]}"}}, status_code=400)
        summary_cache[key] = (time.time(), out)
        return out

    @app.get("/api/timeline")
    async def api_timeline(minutes: int = 60, limit: int = 500):
        minutes = max(1, min(minutes, 7 * 1440))
        limit = max(1, min(limit, 2000))
        return {"timeline": store().timeline_since(time.time() - minutes * 60, limit=limit)}

    @app.get("/api/requests")
    async def api_requests(limit: int = 50):
        limit = max(1, min(limit, 500))
        return {"requests": store().recent_requests(limit)}

    @app.get("/api/usage/hourly")
    async def api_usage_hourly(days: int = 7):
        # dias locais inteiros: de meia-noite de (hoje - days + 1) ate agora
        days = max(1, min(days, 31))
        lt = time.localtime()
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        since = midnight - (days - 1) * 86400
        rows = await asyncio.to_thread(store().hourly_usage, since)
        return {"since": since, "now": time.time(), "days": days, "cells": rows}

    @app.get("/api/samples")
    async def api_samples(minutes: int = 15, limit: int = 2000):
        minutes = max(1, min(minutes, 7 * 1440))
        return {"samples": store().samples_since(time.time() - minutes * 60, limit)}

    @app.get("/api/cache")
    async def api_cache(minutes: int = 15, limit: int = 2000):
        minutes = max(1, min(minutes, 7 * 1440))
        return {"samples": store().cache_samples_since(time.time() - minutes * 60, limit)}

    @app.get("/api/consultants")
    async def api_consultants():
        return await asyncio.to_thread(_consultants_view_sync, cfg, store())

    def toggle(kind: str, consultant: str, enabled: bool):
        if kind not in KINDS:
            return JSONResponse({"error": {"message": f"kind invalido; use {KINDS}"}}, status_code=400)
        if not CID_RE.match(consultant):
            return JSONResponse({"error": {"message": "consultant id invalido"}}, status_code=400)
        return store().set_consultant(kind, consultant, enabled)

    @app.post("/api/consultants/{kind}/{consultant}/enable")
    async def api_enable(kind: str, consultant: str, request: Request):
        if not local_post_ok(request):
            return JSONResponse({"error": {"message": "origem nao permitida"}}, status_code=403)
        return toggle(kind, consultant, True)

    @app.post("/api/consultants/{kind}/{consultant}/disable")
    async def api_disable(kind: str, consultant: str, request: Request):
        if not local_post_ok(request):
            return JSONResponse({"error": {"message": "origem nao permitida"}}, status_code=403)
        return toggle(kind, consultant, False)

    PARK_OPS = {"drop": "excluir o cache", "disk": "standby em disco", "free": "liberar uma vaga"}

    @app.post("/api/park/{op}")
    async def api_park_op(op: str, request: Request):
        """Botoes do painel do park (IK2_PARK): `drop` apaga a conversa guardada de uma vaga, `disk` a deixa em standby
        no disco (libera a RAM fixada, mantem a conversa), `free` abre uma vaga (descarta o subagente mais antigo, depois
        a principal menos recente, nunca a do modelo). Vai ao worker do modelo no ar; o motor atende entre dois pedidos."""
        if not local_post_ok(request):
            return JSONResponse({"error": {"message": "origem nao permitida"}}, status_code=403)
        if op not in PARK_OPS:
            return JSONResponse({"error": {"message": f"operacao invalida; use {list(PARK_OPS)}"}}, status_code=404)
        try:
            req = await request.json()
        except Exception:
            req = {}
        slot = req.get("slot") if isinstance(req, dict) else None
        if op != "free" and not isinstance(slot, int):
            return JSONResponse({"error": {"message": "informe a vaga (slot)"}}, status_code=400)
        live = getattr(sched(), "park_live", None)
        model = (live or {}).get("model")
        port = (sched().models.get(model) or {}).get("port") if model else None
        if not port:
            return JSONResponse({"error": {"message": "nenhum modelo com park no ar"}}, status_code=409)

        def call():
            return httpx.post(f"http://127.0.0.1:{int(port)}/park/{op}",
                              json={"slot": slot} if slot is not None else {}, timeout=240.0)
        try:
            r = await asyncio.to_thread(call)
        except Exception as e:
            return JSONResponse({"error": {"message": f"o motor nao respondeu: {e}"}}, status_code=502)
        try:
            body = r.json()
        except ValueError:
            body = {"error": {"message": r.text[:200]}}
        if isinstance(body, dict):
            body.setdefault("op", op)
            body["label"] = PARK_OPS[op]
            body["model"] = model
        if r.status_code == 200:   # o painel ve a vaga mudar sem esperar o proximo ciclo do sampler
            fresh = await asyncio.to_thread(read_park, int(port))
            if fresh:
                sched().park_live = {"model": model, "ts": time.time(), "data": fresh}
        return JSONResponse(body, status_code=r.status_code)

    @app.get("/api/sessions")
    async def api_sessions(limit: int = 50):
        omp = cfg.get("omp") or {}
        data = await asyncio.to_thread(
            list_sessions, max(1, min(limit, 200)),
            omp.get("stats_db"), omp.get("sessions_dir"))
        return {"sessions": data}

    @app.get("/api/session")
    async def api_session(path: str, max_messages: int = 400):
        omp = cfg.get("omp") or {}
        try:
            return await asyncio.to_thread(
                session_detail, path, omp.get("sessions_dir"),
                max(1, min(max_messages, 2000)))
        except ValueError as e:
            return JSONResponse({"error": {"message": str(e)}}, status_code=400)
        except FileNotFoundError:
            return JSONResponse({"error": {"message": "sessao nao encontrada"}}, status_code=404)

    # ----------------------------------------------------------- chats do dashboard
    def chat_bad(message: str, status: int = 400):
        return JSONResponse({"error": {"message": message, "type": "chat_error"}},
                            status_code=status)

    async def chat_body(request: Request) -> dict:
        raw = await request.body()
        if not raw or not raw.strip():
            return {}
        try:
            body = json.loads(raw)
        except Exception:
            raise ValueError("JSON invalido")
        if not isinstance(body, dict):
            raise ValueError("corpo deve ser um objeto JSON")
        return body

    def chat_field(body: dict, key: str, limit: int, *, strip: bool = False,
                   allow_empty: bool = True, allow_none: bool = True):
        if key not in body:
            return None
        value = body[key]
        if value is None:
            if not allow_none:
                raise ValueError(f"{key} nao pode ser null")
            return None
        if not isinstance(value, str):
            raise ValueError(f"{key} deve ser string")
        if strip:
            value = value.strip()
        if not allow_empty and not value:
            raise ValueError(f"{key} nao pode ser vazio")
        if len(value) > limit:
            raise ValueError(f"{key} maior que {limit} caracteres")
        return value

    @app.get("/api/chats")
    async def api_chats(limit: int = 50):
        limit = max(1, min(limit, 200))
        return {"chats": store().list_chats(limit)}

    @app.post("/api/chats")
    async def api_chat_create(request: Request):
        if not local_post_ok(request):
            return JSONResponse({"error": {"message": "origem nao permitida"}}, status_code=403)
        try:
            body = await chat_body(request)
            title = chat_field(body, "title", MAX_CHAT_TITLE, strip=True)
            model = chat_field(body, "model", MAX_CHAT_MODEL, strip=True)
        except ValueError as e:
            return chat_bad(str(e))
        chat = store().create_chat(title=title, model=model)
        return JSONResponse({"chat": chat}, status_code=201)

    @app.get("/api/chats/{chat_id}")
    async def api_chat_get(chat_id: str):
        if not CHAT_ID_RE.match(chat_id):
            return chat_bad("chat nao encontrado", 404)
        chat = store().get_chat(chat_id)
        if chat is None:
            return chat_bad("chat nao encontrado", 404)
        return {"chat": chat, "messages": store().list_chat_messages(chat_id, 5000)}

    @app.patch("/api/chats/{chat_id}")
    async def api_chat_update(chat_id: str, request: Request):
        if not local_post_ok(request):
            return JSONResponse({"error": {"message": "origem nao permitida"}}, status_code=403)
        if not CHAT_ID_RE.match(chat_id):
            return chat_bad("chat nao encontrado", 404)
        try:
            body = await chat_body(request)
            if "title" not in body and "model" not in body:
                raise ValueError("informe title ou model")
            title = None
            model = None
            if "title" in body:
                title = chat_field(body, "title", MAX_CHAT_TITLE, strip=True,
                                   allow_empty=False, allow_none=False)
            if "model" in body:
                model = chat_field(body, "model", MAX_CHAT_MODEL, strip=True,
                                   allow_empty=False, allow_none=False)
        except ValueError as e:
            return chat_bad(str(e))
        chat = store().update_chat(chat_id, title=title, model=model)
        if chat is None:
            return chat_bad("chat nao encontrado", 404)
        return {"chat": chat}

    @app.delete("/api/chats/{chat_id}")
    async def api_chat_delete(chat_id: str, request: Request):
        if not local_post_ok(request):
            return JSONResponse({"error": {"message": "origem nao permitida"}}, status_code=403)
        if not CHAT_ID_RE.match(chat_id) or not store().delete_chat(chat_id):
            return chat_bad("chat nao encontrado", 404)
        return {"deleted": chat_id}

    @app.post("/api/chats/{chat_id}/messages")
    async def api_chat_message(chat_id: str, request: Request):
        if not local_post_ok(request):
            return JSONResponse({"error": {"message": "origem nao permitida"}}, status_code=403)
        if not CHAT_ID_RE.match(chat_id):
            return chat_bad("chat nao encontrado", 404)
        try:
            body = await chat_body(request)
            role = body.get("role")
            if role not in CHAT_ROLES:
                raise ValueError(f"role invalido; use {list(CHAT_ROLES)}")
            content = body.get("content", "")
            if not isinstance(content, str):
                raise ValueError("content deve ser string")
            if len(content) > MAX_CHAT_CONTENT:
                raise ValueError(f"content maior que {MAX_CHAT_CONTENT} caracteres")
            reasoning = chat_field(body, "reasoning", MAX_CHAT_REASONING)
            error = chat_field(body, "error", MAX_CHAT_ERROR)
            model = chat_field(body, "model", MAX_CHAT_MODEL, strip=True)
            tool_calls = body.get("tool_calls")
            if tool_calls is not None:
                if not isinstance(tool_calls, list):
                    raise ValueError("tool_calls deve ser lista")
                if len(tool_calls) > MAX_CHAT_TOOLS:
                    raise ValueError(f"tool_calls maior que {MAX_CHAT_TOOLS} itens")
                if len(json.dumps(tool_calls, ensure_ascii=False)) > MAX_CHAT_JSON:
                    raise ValueError("tool_calls grande demais")
            tokens = body.get("tokens")
            if tokens is not None:
                if not isinstance(tokens, dict):
                    raise ValueError("tokens deve ser objeto")
                if len(json.dumps(tokens, ensure_ascii=False)) > MAX_CHAT_JSON:
                    raise ValueError("tokens grande demais")
            ts = body.get("ts")
            if ts is not None:
                if isinstance(ts, bool) or not isinstance(ts, (int, float)):
                    raise ValueError("ts deve ser numero")
                try:
                    ts = float(ts)
                except (TypeError, ValueError, OverflowError):
                    raise ValueError("ts invalido")
                if not math.isfinite(ts):
                    raise ValueError("ts invalido")
        except ValueError as e:
            return chat_bad(str(e))
        msg = store().add_chat_message(
            chat_id, role, content, model=model, ts=ts, reasoning=reasoning,
            tool_calls=tool_calls, tokens=tokens, error=error)
        if msg is None:
            return chat_bad("chat nao encontrado", 404)
        return JSONResponse({"message": msg, "chat": store().get_chat(chat_id)},
                            status_code=201)

    @app.get("/api/logs")
    async def api_logs(source: str = "events", lines: int = 200):
        lines = max(1, min(lines, 2000))
        models = set((cfg.get("models") or {}).keys())
        if source == "events":
            path = state_dir / "events.jsonl"
        elif source == "bridge":
            path = state_dir / "bridge.log"
        elif source == "herdr":
            path = state_dir / "herdr-orq.log"
        elif source == "scheduler":
            path = state_dir / "scheduler.out"
        elif source in models:
            path = state_dir / "logs" / f"{source}.log"
        else:
            return JSONResponse({"error": {"message": "source invalida"}}, status_code=404)
        return {"source": source, "path": str(path), "lines": tail_lines(path, lines)}

    @app.get("/api/stream")
    async def api_stream(request: Request):
        async def gen():
            yield b"retry: 2000\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    view = await asyncio.to_thread(_consultants_view_sync, cfg, store())
                    data = json.dumps(snapshot(view), ensure_ascii=False, separators=(",", ":"))
                    yield f"event: snapshot\ndata: {data}\n\n".encode()
                except Exception as e:                      # nunca derruba o stream
                    payload = json.dumps({"error": repr(e)})
                    yield f"event: error\ndata: {payload}\n\n".encode()
                await asyncio.sleep(2)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})
