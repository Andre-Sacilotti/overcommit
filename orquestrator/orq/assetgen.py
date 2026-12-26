"""Assets para game dev sob pedido de um agente: POST /v1/assets/generate {tipo: textura|modelo3d, prompt, out_dir, ...}.

O job reserva a GPU no agendador (gpu_lease: o LLM sai quando ocioso, o motor guarda as conversas no disco com
IK2_PARK_KEEP, os pedidos novos esperam na fila), roda as etapas de GPU, solta a reserva (o LLM ja volta a carregar)
e faz as etapas de CPU (pos-processamento no Blender, previews) com o LLM carregando em paralelo.

Etapas (tools/assetgen/):
- textura: texture.py (Qwen-Image sem emenda + normal/altura/rugosidade/AO) -> blender_material.py (preview)
- modelo3d: model3d_ref.py (referencia + recorte) -> gerador imagem->3D (env conda) -> blender_post.py (malha,
  escala, origem, GLB) -> render de 3 vistas
- modelo3d com partes: ... gerador -> parts_render.py (env ag-hy21: vistas com o id da face) -> parts_find.py
  (env ag-seg: Qwen3-VL acha cada parte pelo nome/descricao, SAM 2 recorta, votos por face) -> [solta a GPU] ->
  blender_parts.py (corta, fecha os furos, pivos, efeitos, animacoes, GLB + partes.json) -> previews (repouso,
  pose aberta, partes coloridas)
Saida em <out_dir>/assets/generated/<slug>-<data>/ com report.json."""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

ORQ = Path(__file__).resolve().parent.parent
# (os testes trocam as ferramentas, o Blender e os envs por falsos)
TOOLS = Path(os.environ.get("ORQ_ASSET_TOOLS") or ORQ / "tools/assetgen")
ASSETGEN = Path.home() / "strata/assetgen"
BLENDER = os.environ.get("ORQ_BLENDER", "blender")
PYTHON = os.environ.get("ORQ_ASSET_PYTHON", str(Path.home() / "anaconda3/bin/python3"))
CONDA_ENVS = Path(os.environ.get("ORQ_ASSET_CONDA") or Path.home() / "anaconda3/envs")

DEFAULTS = {
    "enabled": True,
    "gpu": "1",               # (com a reserva as duas estao livres; a 0 tem o desktop)
    "generator": "hy21",      # (padrao; o pedido pode trocar com "gerador") hy21 (Hunyuan3D-2.1, forma + textura PBR) | trellis (TRELLIS image-large)
    "texture_seam": "circular",
    "texture_normals": "deepbump",
    "max_tris": 20000,
    "lease_max_s": 1800,
    "lease_wait_s": 900,
    "timeout_s": {"textura": 900, "modelo3d": 1800, "cpu": 600, "partes": 900},
    "allowed_roots": ["~"],   # out_dir tem de ficar dentro de uma destas pastas
}
GENERATORS = {
    "hy21": {"env": "ag-hy21", "script": "gen_hy21.py"},
    "trellis": {"env": "ag-trellis", "script": "gen_trellis.py"},
}


class AssetError(RuntimeError):
    pass


# partes animaveis (modelo3d): o agente nomeia, o pipeline acha na malha (parts_find.py) e corta (blender_parts.py)
MOVIMENTOS = {"dobradica": "dobradica", "dobradiça": "dobradica", "hinge": "dobradica", "gira": "gira",
              "girar": "gira", "giro": "gira", "rotacao": "gira", "rotação": "gira", "rotate": "gira", "spin": "gira",
              "desliza": "desliza", "deslizar": "desliza", "slide": "desliza", "gaveta": "desliza", "fixo": "fixo",
              "fixa": "fixo", "fixed": "fixo", "efeito": "efeito", "effect": "efeito", "fx": "efeito"}
LADOS = {"esquerda": "esquerda", "left": "esquerda", "direita": "direita", "right": "direita", "cima": "cima",
         "top": "cima", "baixo": "baixo", "bottom": "baixo", "tras": "tras", "trás": "tras", "back": "tras",
         "fora": "fora", "outer": "fora"}
MAX_PARTES = 8


def _parts(raw) -> list[dict] | None:
    if raw in (None, "", []):
        return None
    if not isinstance(raw, list) or len(raw) > MAX_PARTES:
        raise AssetError(f"partes: uma lista de 1 a {MAX_PARTES} partes")
    out, seen = [], set()
    for i, p in enumerate(raw):
        if not isinstance(p, dict):
            raise AssetError(f"partes[{i}]: objeto esperado")
        nome = _slug(str(p.get("nome") or "")).replace("-", "_")[:32]
        if nome in ("", "asset", "corpo") or nome in seen:
            raise AssetError(f"partes[{i}]: nome vazio, repetido ou reservado ('corpo')")
        desc = str(p.get("descricao") or "").strip()
        if not 2 <= len(desc) <= 200:
            raise AssetError(f"partes[{i}]: descricao de 2 a 200 caracteres (em ingles, so a parte)")
        mov = MOVIMENTOS.get(str(p.get("movimento") or "fixo").strip().lower())
        if mov is None:
            raise AssetError(f"partes[{i}]: movimento deve ser dobradica, gira, desliza, fixo ou efeito")
        q = {"nome": nome, "descricao": desc, "movimento": mov}
        if p.get("lado"):
            q["lado"] = LADOS.get(str(p["lado"]).strip().lower())
            if q["lado"] is None:
                raise AssetError(f"partes[{i}]: lado deve ser esquerda, direita, cima, baixo, tras ou fora")
        if p.get("eixo"):
            q["eixo"] = str(p["eixo"]).strip().lower()
            if q["eixo"] not in ("x", "y", "z"):
                raise AssetError(f"partes[{i}]: eixo deve ser x, y ou z (do Godot)")
        try:
            for k, lo, hi in (("angulo_max", 5, 180), ("distancia_m", 0.005, 50)):
                if p.get(k) is not None:
                    q[k] = float(p[k])
                    if not lo <= q[k] <= hi:
                        raise AssetError(f"partes[{i}]: {k} fora de {lo}..{hi}")
            if p.get("quantidade") is not None:
                q["quantidade"] = int(p["quantidade"])
                if not 1 <= q["quantidade"] <= 4:
                    raise AssetError(f"partes[{i}]: quantidade fora de 1..4")
        except (TypeError, ValueError) as e:
            raise AssetError(f"partes[{i}]: parametro invalido: {e}") from None
        seen.add(nome)
        out.append(q)
    return out


def settings(cfg: dict) -> dict:
    s = {**DEFAULTS, **(cfg.get("assetgen") or {})}
    s["timeout_s"] = {**DEFAULTS["timeout_s"], **((cfg.get("assetgen") or {}).get("timeout_s") or {})}
    return s


def _slug(text: str) -> str:
    import re
    import unicodedata
    t = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return (re.sub(r"[^a-zA-Z0-9]+", "-", t.lower()).strip("-")[:40].rstrip("-")) or "asset"


def validate(body: dict, roots: list[str] | None = None) -> dict:
    tipo = str(body.get("tipo") or "").strip().lower().replace("-", "").replace(" ", "")
    tipo = {"texture": "textura", "model": "modelo3d", "modelo": "modelo3d", "model3d": "modelo3d",
            "3d": "modelo3d"}.get(tipo, tipo)
    if tipo not in ("textura", "modelo3d"):
        raise AssetError("tipo deve ser 'textura' ou 'modelo3d'")
    prompt = str(body.get("prompt") or "").strip()
    if not 3 <= len(prompt) <= 1500:
        raise AssetError("prompt vazio ou longo demais (ate 1500 caracteres)")
    out_dir = Path(str(body.get("out_dir") or "")).expanduser()
    if not out_dir.is_absolute() or not out_dir.is_dir():
        raise AssetError(f"out_dir precisa ser uma pasta existente, caminho absoluto: {out_dir}")
    allowed = [Path(r).expanduser().resolve() for r in (roots or DEFAULTS["allowed_roots"])]
    od = out_dir.resolve()
    if not any(od == r or r in od.parents for r in allowed):
        raise AssetError(f"out_dir precisa ficar dentro de: {', '.join(map(str, allowed))}")
    r = {"tipo": tipo, "prompt": prompt, "out_dir": out_dir.resolve()}
    try:
        r["tamanho_m"] = float(body.get("tamanho_m") or 1.0)
        r["max_tris"] = int(body.get("max_tris") or DEFAULTS["max_tris"])
        r["rugosidade"] = float(body.get("rugosidade") if body.get("rugosidade") is not None else 0.7)
        seed = body.get("seed")
        r["seed"] = int(seed) if seed is not None and int(seed) >= 0 else secrets.randbelow(2 ** 31 - 1)
    except (TypeError, ValueError) as e:
        raise AssetError(f"parametro invalido: {e}") from None
    if not 0.01 <= r["tamanho_m"] <= 500:
        raise AssetError("tamanho_m fora de 0.01..500")
    if not 300 <= r["max_tris"] <= 300000:
        raise AssetError("max_tris fora de 300..300000")
    r["rugosidade"] = min(1.0, max(0.05, r["rugosidade"]))
    r["nome"] = _slug(str(body.get("nome") or prompt))
    g = str(body.get("gerador") or "").strip().lower()
    g = {"hunyuan": "hy21", "hunyuan3d": "hy21", "detalhado": "hy21", "rapido": "trellis", "rápido": "trellis"}.get(g, g)
    if g and g not in GENERATORS:
        raise AssetError(f"gerador deve ser um de: {', '.join(GENERATORS)}")
    r["gerador"] = g or None
    r["partes"] = _parts(body.get("partes"))
    if r["partes"] and tipo != "modelo3d":
        raise AssetError("partes so vale para tipo modelo3d")
    if r["partes"] and (r["gerador"] or DEFAULTS["generator"]) != "hy21":
        raise AssetError("partes precisa do gerador hy21 (malha com textura nos dois lados)")
    return r


async def _run(cmd: list[str], log, timeout: float, env: dict | None = None, cwd: Path | None = None) -> str:
    """Roda um passo; o log do passo vai para o job.log. Devolve a ultima linha (os scripts imprimem um JSON nela)."""
    log.write(f"\n$ {' '.join(map(str, cmd))}\n".encode())
    log.flush()
    proc = await asyncio.create_subprocess_exec(*map(str, cmd), stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT, env=env,
                                                cwd=str(cwd) if cwd else None, start_new_session=True)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException:   # (timeout ou o cliente desistiu: nada fica segurando a GPU)
        with __import__("contextlib").suppress(ProcessLookupError):
            os.killpg(proc.pid, 9)
        await proc.wait()
        raise
    log.write(out)
    log.flush()
    if proc.returncode != 0:
        tail = out.decode(errors="replace")[-1500:]
        raise AssetError(f"{Path(str(cmd[1] if len(cmd) > 1 else cmd[0])).name} saiu com codigo {proc.returncode}: {tail}")
    lines = [ln for ln in out.decode(errors="replace").splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def _last_json(line: str) -> dict:
    try:
        v = json.loads(line)
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def _conda_cmd(env_name: str) -> tuple[list[str], dict]:
    env = {k: v for k, v in os.environ.items() if k != "LD_LIBRARY_PATH"}   # (a lib64 do CUDA 12.2 quebra as rodas)
    env.update(HY3DGEN_MODELS=str(ASSETGEN / "models"), HF_HUB_OFFLINE="1",
               PYTORCH_CUDA_ALLOC_CONF="expandable_segments:True",
               PYTHONNOUSERSITE="1")        # (os pacotes de ~/.local/lib/python3.x nao entram nos envs)
    return [str(CONDA_ENVS / env_name / "bin/python")], env


async def generate(sched, cfg: dict, req: dict, progress=lambda phase: None) -> dict:
    """Um job (req ja validado). progress(fase): waiting_gpu, reference, generator, parts, texture, post."""
    s = settings(cfg)
    t0 = time.monotonic()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = req["out_dir"] / "assets" / "generated" / f"{req['nome']}-{stamp}"
    work = dest / ".work"
    work.mkdir(parents=True, exist_ok=True)
    (dest / "prompt.json").write_text(json.dumps({k: str(v) if isinstance(v, Path) else v for k, v in req.items()},
                                                 indent=1, ensure_ascii=False))
    gpu = str(s["gpu"])
    times: dict[str, float] = {}
    rep: dict = {"tipo": req["tipo"], "prompt": req["prompt"], "seed": req["seed"], "dir": str(dest)}
    lease = None
    sched.emit("asset_job", phase="start", tipo=req["tipo"], dir=str(dest))
    with open(work / "job.log", "ab") as log:
        try:
            t = time.monotonic()
            progress("waiting_gpu")
            lease = await sched.gpu_lease(f"assets:{req['tipo']}", s["lease_max_s"], s["lease_wait_s"])
            times["lease_wait_s"] = round(time.monotonic() - t, 1)
            rep["llm_unloaded"] = lease.get("unloaded")
            t = time.monotonic()
            if req["tipo"] == "textura":
                progress("texture")
                line = await _run([PYTHON, TOOLS / "texture.py", "--prompt", req["prompt"], "--out", dest,
                                   "--seed", req["seed"], "--gpu", gpu, "--seam", s["texture_seam"],
                                   "--normals", s["texture_normals"], "--rough", req["rugosidade"]],
                                  log, s["timeout_s"]["textura"], cwd=TOOLS)
                rep["texture"] = _last_json(line)
                times["gpu_s"] = round(time.monotonic() - t, 1)
            else:
                progress("reference")
                partes = req.get("partes")
                ref_prompt = req["prompt"]
                if partes:   # (cada parte tem de aparecer na vista 3/4 da referencia)
                    ref_prompt = (ref_prompt.rstrip(". ") + ". Clearly visible: " +
                                  "; ".join(q["descricao"] for q in partes))
                line = await _run([PYTHON, TOOLS / "model3d_ref.py", "--prompt", ref_prompt, "--out", work,
                                   "--seed", req["seed"], "--gpu", gpu], log, s["timeout_s"]["textura"], cwd=TOOLS)
                rep["reference"] = _last_json(line)
                times["reference_s"] = round(time.monotonic() - t, 1)
                gname = req.get("gerador") or s["generator"]
                g = GENERATORS[gname]
                py, env = _conda_cmd(g["env"])
                env["CUDA_VISIBLE_DEVICES"] = gpu
                t = time.monotonic()
                progress("generator")
                line = await _run(py + [TOOLS / g["script"], "--image", work / "ref_rgba.png", "--out",
                                        work / "raw.glb", "--seed", req["seed"]],
                                  log, s["timeout_s"]["modelo3d"], env=env, cwd=TOOLS)
                rep["generator"] = {"name": gname, **_last_json(line)}
                times["generator_s"] = round(time.monotonic() - t, 1)
                if partes:
                    # achar as partes (GPU, ainda na reserva): vistas com o id da face, Qwen3-VL + SAM 2, votos
                    t = time.monotonic()
                    progress("parts")
                    (work / "parts.json").write_text(json.dumps(partes, ensure_ascii=False))
                    py, env = _conda_cmd("ag-hy21")
                    env["CUDA_VISIBLE_DEVICES"] = gpu
                    await _run(py + [TOOLS / "parts_render.py", "--mesh", work / "raw.glb", "--out",
                                     work / "views.npz"], log, s["timeout_s"]["partes"], env=env, cwd=TOOLS)
                    py, env = _conda_cmd("ag-seg")
                    env["CUDA_VISIBLE_DEVICES"] = gpu
                    line = await _run(py + [TOOLS / "parts_find.py", "--mesh", work / "raw.glb", "--views",
                                            work / "views.npz", "--parts", work / "parts.json", "--out",
                                            work / "parts", "--ref", work / "ref_rgba.png"],
                                      log, s["timeout_s"]["partes"], env=env, cwd=TOOLS)
                    pf = _last_json(line)
                    rep["parts_find"] = {k: pf.get(k) for k in ("vlm_s", "sam_s", "peak_gib", "total_s")}
                    times["parts_s"] = round(time.monotonic() - t, 1)
        finally:
            if lease is not None:
                rel = sched.gpu_release(lease["lease_id"], reload=True)
                rep["llm_reload"] = (rel or {}).get("reload")
        # CPU: o LLM ja esta voltando para a GPU
        t = time.monotonic()
        progress("post")
        if req["tipo"] == "textura":
            await _run([BLENDER, "-b", "--factory-startup", "-P", TOOLS / "blender_material.py", "--", dest,
                        dest / "preview_material.png"], log, s["timeout_s"]["cpu"])
            rep["files"] = {k: str(dest / f"{k}.png") for k in ("albedo", "normal", "height", "roughness", "ao")}
            rep["previews"] = [str(dest / "preview_material.png"), str(dest / "preview_tile.png")]
        elif req.get("partes"):
            glb = dest / f"{req['nome']}.glb"
            pj = dest / "partes.json"
            await _run([BLENDER, "-b", "--factory-startup", "-P", TOOLS / "blender_parts.py", "--", work / "raw.glb",
                        work / "parts" / "labels.npz", work / "parts.json", work / "parts" / "parts_find.json", glb,
                        req["tamanho_m"], req["max_tris"], pj, work / "posed.glb", work / "colored.glb"],
                       log, s["timeout_s"]["cpu"])
            info = json.loads(pj.read_text())
            w, h, d = info.get("tamanho_m") or [None] * 3
            rep["mesh"] = {"tris": info.get("tris"), "tris_in": info.get("tris_in"), "size_m": [w, d, h]}
            rep["partes"] = {"nos": info.get("nos"), "faltaram": info.get("faltaram"), "fps": info.get("fps")}
            for src, name in ((glb, "preview"), (work / "posed.glb", "preview_aberto"),
                              (work / "colored.glb", "preview_partes")):
                await _run([BLENDER, "-b", "--factory-startup", "-P", TOOLS / "render_views.py", "--", src,
                            dest / name], log, s["timeout_s"]["cpu"])
            # (um AnimationPlayer por animacao: o importado toca uma por vez, e a porta pararia o registro)
            (dest / "partes.gd").write_bytes((TOOLS / "partes.gd").read_bytes())
            rep["files"] = {"glb": str(glb), "partes": str(pj), "script": str(dest / "partes.gd"),
                            "reference": str(dest / "reference.png")}
            (dest / "reference.png").write_bytes((work / "ref.png").read_bytes())
            rep["previews"] = [str(dest / f"{n}.png") for n in ("preview", "preview_aberto", "preview_partes")]
        else:
            glb = dest / f"{req['nome']}.glb"
            await _run([BLENDER, "-b", "--factory-startup", "-P", TOOLS / "blender_post.py", "--", work / "raw.glb",
                        glb, req["tamanho_m"], req["max_tris"], work / "post.json"], log, s["timeout_s"]["cpu"])
            rep["mesh"] = json.loads((work / "post.json").read_text())
            await _run([BLENDER, "-b", "--factory-startup", "-P", TOOLS / "render_views.py", "--", glb,
                        dest / "preview"], log, s["timeout_s"]["cpu"])
            rep["files"] = {"glb": str(glb), "reference": str(dest / "reference.png")}
            (dest / "reference.png").write_bytes((work / "ref.png").read_bytes())
            rep["previews"] = [str(dest / "preview.png")]
        times["post_s"] = round(time.monotonic() - t, 1)
    times["total_s"] = round(time.monotonic() - t0, 1)
    rep["times"] = times
    rep["ok"] = True
    (dest / "report.json").write_text(json.dumps(rep, indent=1, ensure_ascii=False))
    sched.emit("asset_job", phase="done", tipo=req["tipo"], dir=str(dest), total_s=times["total_s"])
    return rep


JOBS: dict[str, dict] = {}   # (os ultimos jobs, para o GET de quem pediu com async)


def _job_view(j: dict) -> dict:
    v = {"job_id": j["id"], "state": j["state"], "phase": j["phase"], "tipo": j["tipo"],
         "age_s": round(time.monotonic() - j["t0"], 1)}
    if j["state"] == "done":
        v["result"] = j["result"]
    elif j["state"] in ("failed", "cancelled"):
        v["error"] = j["error"]
    return v


async def _job_run(sched, cfg: dict, job: dict, req: dict):
    def progress(phase):
        job["phase"] = phase
    try:
        job["result"] = await generate(sched, cfg, req, progress)
        job["state"] = "done"
    except asyncio.CancelledError:
        job["state"], job["error"] = "cancelled", {"message": "cancelado", "type": "cancelled"}
        sched.emit("asset_job", phase="cancelled", id=job["id"])
    except Exception as e:
        job["state"] = "failed"
        job["error"] = {"message": f"{type(e).__name__}: {e}" if not isinstance(e, AssetError) else str(e),
                        "type": "asset_failed"}
        sched.emit("asset_job", phase="failed", id=job["id"], error=repr(e)[:500])
    job["phase"] = job["state"]


def register_assetgen_api(app: FastAPI, cfg: dict):
    from orq.api import local_post_ok

    def err(status: int, msg: str, kind: str):
        return JSONResponse({"ok": False, "error": {"message": msg, "type": kind}}, status)

    @app.post("/v1/assets/generate")
    async def assets_generate(request: Request):
        """Sincrono por padrao (devolve o relatorio); com "async": true devolve {job_id} na hora (202) e o
        andamento sai em GET /v1/assets/jobs/{job_id} (DELETE cancela e solta a GPU)."""
        if not local_post_ok(request):
            return err(403, "origem nao permitida", "forbidden")
        try:
            body = await request.json()
        except Exception:
            body = None
        if not isinstance(body, dict):
            return err(400, "corpo JSON esperado", "bad_request")
        sched = request.app.state.sched
        s = settings(cfg)
        if not s["enabled"]:
            return err(503, "gerador de assets desligado (assetgen.enabled)", "disabled")
        try:
            req = validate(body, s["allowed_roots"])
        except AssetError as e:
            return err(422, str(e), "asset_error")
        if body.get("async"):
            job = {"id": secrets.token_hex(6), "state": "running", "phase": "queued", "tipo": req["tipo"],
                   "t0": time.monotonic(), "result": None, "error": None}
            job["task"] = asyncio.create_task(_job_run(sched, cfg, job, req), name=f"asset-{job['id']}")
            JOBS[job["id"]] = job
            for old in [k for k, j in JOBS.items() if j["state"] != "running"][:-50]:
                JOBS.pop(old, None)
            return JSONResponse(_job_view(job), 202)
        try:
            return await generate(sched, cfg, req)
        except AssetError as e:
            return err(422, str(e), "asset_error")
        except Exception as e:   # (LeaseBusy e afins: a GPU nao saiu a tempo)
            sched.emit("asset_job", phase="failed", error=repr(e)[:500])
            return err(503, f"{type(e).__name__}: {e}", "asset_failed")

    @app.get("/v1/assets/jobs/{job_id}")
    async def assets_job(job_id: str):
        j = JOBS.get(job_id)
        return _job_view(j) if j else err(404, "job desconhecido", "not_found")

    @app.delete("/v1/assets/jobs/{job_id}")
    async def assets_job_cancel(job_id: str, request: Request):
        if not local_post_ok(request):
            return err(403, "origem nao permitida", "forbidden")
        j = JOBS.get(job_id)
        if not j:
            return err(404, "job desconhecido", "not_found")
        if j["state"] == "running":
            j["task"].cancel()
            with __import__("contextlib").suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(j["task"]), 30)
        return _job_view(j)
