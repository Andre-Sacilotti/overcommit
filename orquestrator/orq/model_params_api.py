"""Rotas do dashboard para editar os parametros de runtime dos modelos.

GET  /api/model-params          -> valores desejados, suporte por flag, baseline
POST/PUT /api/model-params      -> grava -ts/-ctk/-ctv/-c no config.yaml; no
                                   coder/Strata grava --max-context no profile
POST /api/model-params/reset    -> volta esses campos ao baseline imutavel

Os POSTs checam Host/Origin (`local_post_ok`). A troca vale para o **proximo
carregamento** do modelo: a definicao em memoria do agendador e atualizada, mas
um backend ja no ar continua rodando com os valores antigos (nenhum request em
voo e derrubado e nenhum modelo e recarregado por causa desta API).
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .api import local_post_ok
from .model_params import (
    CTX_MAX,
    CTX_MIN,
    KV_QUANTS,
    PARAM_FIELDS,
    PARAM_FLAGS,
    PROFILE_CTX_MAX,
    PROFILE_CTX_MIN,
    PROFILE_CTX_RECOMMENDED,
    SPLIT_MAX_PARTS,
    ParamError,
    apply_config_updates,
    baseline_differences,
    baseline_meta,
    default_baseline_path,
    extract_model_params,
    load_baseline,
    model_params_view,
    reset_config_to_baseline,
)

MAX_BODY = 64 * 1024


def _error(status: int, message: str, kind: str = "model_params_error", **extra):
    body = {"error": {"message": message, "type": kind}}
    body.update(extra)
    return JSONResponse(body, status_code=status)


def register_model_params_api(app: FastAPI, cfg: dict):
    raw_config = cfg.get("config_path") or str(Path(__file__).resolve().parent.parent / "config.yaml")
    config_path = Path(raw_config).expanduser()
    baseline_path = default_baseline_path(config_path, cfg)
    lock = asyncio.Lock()

    def sched():
        return app.state.sched

    def view() -> dict:
        s = sched()
        baseline = None
        baseline_error = None
        try:
            baseline = load_baseline(baseline_path)
        except ParamError as e:
            baseline_error = str(e)
        config_dir = config_path.parent
        diffs = baseline_differences(baseline, s.models, config_dir=config_dir)
        models: dict = {}
        for mid, model in s.models.items():
            item = model_params_view(mid, model, config_dir=config_dir)
            running = s.loaded_params.get(mid) if s.current == mid else None
            pending = []
            if running and s.current == mid:
                for key in PARAM_FIELDS:
                    if not item["supports"].get(key):
                        continue
                    if str(running.get(key)) != str(item["values"].get(key)):
                        pending.append(key)
            item["running"] = running
            item["loaded"] = bool(s.current == mid)
            item["baseline"] = (baseline or {}).get("models", {}).get(mid) if baseline else None
            item["differs_from_baseline"] = diffs.get(mid, [])
            item["pending_fields"] = pending
            item["applies_next_load"] = bool(pending)
            models[mid] = item
        meta = baseline_meta(baseline, baseline_path)
        if baseline_error:
            meta["error"] = baseline_error
        warnings = []
        for mid, item in models.items():
            for warning in item.get("warnings") or []:
                warnings.append(f"{mid}: {warning}")
        return {
            "ok": True,
            "config_path": str(config_path),
            "config_writable": config_path.exists() and os.access(config_path, os.W_OK),
            "baseline": meta,
            "active": {"state": s.state, "model": s.current},
            "models": models,
            "warnings": warnings,
            "limits": {
                "ctx_min": CTX_MIN,
                "ctx_max": CTX_MAX,
                "profile_ctx_min": PROFILE_CTX_MIN,
                "profile_ctx_max": PROFILE_CTX_MAX,
                "profile_ctx_recommended": PROFILE_CTX_RECOMMENDED,
                "kv_quants": list(KV_QUANTS),
                "split_max_parts": SPLIT_MAX_PARTS,
                "fields": list(PARAM_FIELDS),
                "flags": dict(PARAM_FLAGS),
            },
            "note": ("mudancas valem no proximo carregamento do modelo; "
                     "um modelo ja no ar continua com os valores antigos ate ser recarregado. "
                     "No coder/Strata o contexto e --max-context no profile do engine"),
        }

    async def read_body(request: Request) -> dict:
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise ParamError("corpo grande demais")
        if not raw.strip():
            return {}
        try:
            body = json.loads(raw)
        except ValueError as e:
            raise ParamError(f"JSON invalido: {e}") from e
        if not isinstance(body, dict):
            raise ParamError("corpo deve ser um objeto JSON")
        return body

    def payload_models(body: dict) -> dict:
        """Aceita {"models": {...}}, {"model": "x", "ctx": ...} ou o mapa direto."""
        if "models" in body:
            models = body["models"]
            if not isinstance(models, dict):
                raise ParamError("`models` deve ser um objeto {modelo: {campo: valor}}")
            return models
        model = body.get("model")
        if isinstance(model, str):
            fields = {k: v for k, v in body.items() if k in PARAM_FIELDS}
            if not fields:
                raise ParamError(f"informe ao menos um campo ({', '.join(PARAM_FIELDS)})")
            return {model: fields}
        return body

    def check_memory(mid: str, fields: dict) -> str | None:
        s = sched()
        model = s.models.get(mid)
        if model is None:
            return f"modelo desconhecido no agendador: {mid!r}"
        supports = extract_model_params(model, config_dir=config_path.parent)["supports"]
        for key in fields:
            if key not in PARAM_FLAGS:
                continue                    # validate_updates devolve o erro exato
            if not supports.get(key):
                return f"{mid}: o modelo nao usa {PARAM_FLAGS[key]} em memoria"
        return None

    def update_scheduler(models: dict) -> list[str]:
        """Atualiza a definicao em memoria; devolve quem esta no ar (proximo load)."""
        s = sched()
        next_load: list[str] = []
        for mid, fields in models.items():
            if s.update_model_params(mid, fields):
                next_load.append(mid)
        return next_load

    @app.get("/api/model-params")
    async def get_model_params():
        return view()

    @app.put("/api/model-params")
    async def put_model_params(request: Request):
        return await _apply(request)

    @app.post("/api/model-params")
    async def post_model_params(request: Request):
        return await _apply(request)

    async def _apply(request: Request):
        if not local_post_ok(request):
            return _error(403, "origem nao permitida", "forbidden")
        try:
            body = await read_body(request)
            updates = payload_models(body)
            if not isinstance(updates, dict) or not updates:
                raise ParamError("nenhuma alteracao informada")
            for mid, fields in updates.items():
                if isinstance(fields, dict):
                    problem = check_memory(mid, fields)
                    if problem:
                        return _error(400, problem)
            async with lock:
                result = await asyncio.to_thread(apply_config_updates, config_path, updates)
                next_load = update_scheduler(result["changed"])
                sched().emit("model_params_apply", models=",".join(result["changed"]),
                             applies="next_load",
                             in_flight=sched().inflight.get(sched().current or "", 0),
                             backup=result["backup"])
        except ParamError as e:
            return _error(400, str(e))
        except OSError as e:
            return _error(500, f"falha ao gravar config/profile: {e}")
        except Exception as e:      # nunca deixa a rota derrubar o agendador
            return _error(500, f"falha interna ao aplicar parametros: {e!r}")
        note = "config/profile gravado; aplica no proximo load do modelo"
        if next_load:
            note = ("config/profile gravado; " + ", ".join(next_load) +
                    " esta/no ar: aplica no proximo load (o backend atual continua com os valores antigos)")
        return {
            "ok": True,
            "changed": result["changed"],
            "config_changed": result.get("config_changed") or {},
            "profile_changed": result.get("profile_changed") or {},
            "backup": result["backup"],
            "backups": result.get("backups") or [],
            "profiles": result.get("profiles") or [],
            "config_path": result["config_path"],
            "applies_next_load": next_load,
            "note": note,
        }

    @app.post("/api/model-params/reset")
    async def post_model_params_reset(request: Request):
        if not local_post_ok(request):
            return _error(403, "origem nao permitida", "forbidden")
        if not baseline_path.exists():
            return _error(409, f"baseline nao encontrado em {baseline_path}; "
                               "crie com `python3 -m orq.model_params snapshot --config config.yaml`")
        try:
            body = await read_body(request)
            only = None
            if body:
                if "models" in body:
                    only = body["models"]
                    if not isinstance(only, list) or not all(isinstance(x, str) for x in only):
                        raise ParamError("`models` deve ser uma lista de nomes")
                elif "model" in body:
                    if not isinstance(body["model"], str):
                        raise ParamError("`model` deve ser texto")
                    only = [body["model"]]
                elif any(k in PARAM_FIELDS for k in body):
                    raise ParamError("para reset use {\"models\": [...]} ou {\"model\": \"nome\"}")
                elif body:
                    raise ParamError("corpo invalido; use {\"models\": [...]} ou vazio para todos")
            async with lock:
                result = await asyncio.to_thread(
                    reset_config_to_baseline, config_path, baseline_path, only)
                changed = result.get("changed") or {}
                next_load = update_scheduler(changed) if changed else []
                if changed:
                    sched().emit("model_params_reset", models=",".join(changed),
                                 backup=result.get("backup"),
                                 applies="next_load",
                                 in_flight=sched().inflight.get(sched().current or "", 0))
        except ParamError as e:
            status = 409 if "baseline" in str(e).lower() else 400
            return _error(status, str(e))
        except OSError as e:
            return _error(500, f"falha ao resetar {config_path}: {e}")
        except Exception as e:
            return _error(500, f"falha interna ao resetar parametros: {e!r}")
        note = ("parametros restaurados do baseline; aplica no proximo load"
                if changed else "os modelos editaveis ja estavam no baseline")
        if next_load:
            note = ("parametros restaurados do baseline; " + ", ".join(next_load) +
                    " continua no ar: aplica no proximo load (valores atuais ate recarregar)")
        return {
            "ok": True,
            "changed": changed,
            "config_changed": result.get("config_changed") or {},
            "profile_changed": result.get("profile_changed") or {},
            "skipped": result.get("skipped") or [],
            "backup": result.get("backup"),
            "backups": result.get("backups") or [],
            "profiles": result.get("profiles") or [],
            "baseline": result.get("baseline"),
            "applies_next_load": next_load,
            "note": note,
        }
