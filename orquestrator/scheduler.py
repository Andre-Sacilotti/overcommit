#!/usr/bin/env python3
"""orquestrator: agendador de modelos locais (um backend na GPU por vez).

Proxy OpenAI-compativel em :8080. Cada `model` do pedido e um backend (um processo:
`strata serve`, `llama serve`, `rustingstrata serve`...). No maximo UM backend vive por vez.
Trocar = esperar os pedidos em voo acabarem -> parar o atual -> esperar a VRAM liberar ->
subir o proximo -> esperar ficar pronto. Politica de quem sobe: ver `Scheduler._may_switch`.

    python3 scheduler.py --config config.yaml            # serve
    python3 scheduler.py --config config.yaml --check    # valida e mostra os comandos

Endpoints: POST /v1/chat/completions, GET /v1/models, GET /health, GET /status,
           POST /admin/load/{id}, POST /admin/stop,
           POST /admin/personaplex/start|stop, GET /admin/personaplex/status,
           POST /admin/voice/start|stop, GET /admin/voice/status,
           GET/POST/PUT /api/model-params, POST /api/model-params/reset

Voz local (porta 8998) e exclusiva com o LLM: pedidos de texto param o backend
de voz ativo antes de enfileirar; `/admin/personaplex/start` aceita
`backend=personaplex|turnbased|nemotron` (JSON ou query) e para o LLM ocioso
antes de subir a voz. Ver `orq/personaplex.py` e `docs/personaplex.md`.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import copy
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import psutil
import uvicorn
import yaml

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from orq.api import local_post_ok, register_api
from orq.assetgen import register_assetgen_api
from orq.chat_tools_api import register_chat_tools_api
from orq.dashboard import register_dashboard
from orq.dupguard import DupGuard, empty_completion, empty_sse, origin
from orq.gpuclock import GpuClock
from orq.kvcache import KVDiskCache, cache_key, kv_settings
from orq.leakguard import LEAK_FORMATS, MIRO_MARKERS, guard_json, guarded_sse, miro_nudge
from orq.model_params import apply_values_to_model, extract_model_params
from orq.model_params_api import register_model_params_api
from orq.persistent_api import register_persistent_api
from orq.personaplex import (
    PersonaPlexBusy,
    PersonaPlexError,
    PersonaPlexManager,
    PersonaPlexUnavailable,
    PersonaPlexUnknownBackend,
)
from orq.store import Store
from orq.telemetry import RequestTrace, SSEUsageParser, parse_usage_timings, sampler

# Cabecalhos de sessao do opencode (2.4: todo pedido leva x-opencode-session-id; o de subagente leva tambem
# x-opencode-parent-session-id). Repassados ao motor (so esses): o serve/server.py do maya os transforma em
# GEN conv=/sub= e o IK2_PARK do Inkling-2-Mini larga sem copiar a conversa que a sessao abandonou (compactacao) e
# guarda a de subagente so na RAM (01/12/2026).
SESSION_HEADERS = ("x-opencode-session-id", "x-opencode-parent-session-id")


def log_name(mid: str) -> str:
    """O id do modelo e o nome real ("Inkling-2-Mini (UD-Q4_K_XL)"): no arquivo de log vira "Inkling-2-Mini_UD-Q4_K_XL"."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", mid).strip("_") or "model"

DEFAULTS = {
    "listen": {"host": "127.0.0.1", "port": 8080},
    "state_dir": "~/.local/state/orquestrator",
    # busy_mib: VRAM (soma dos processos de computacao) abaixo da qual a GPU conta como livre.
    # ignore_re: processos de desktop (ex.: o decodificador de midia do Firefox segura ~300 MiB) nao contam.
    "gpu": {"check": True, "busy_mib": 500, "free_timeout_s": 90, "poll_s": 1.0,
            "ignore_re": r"firefox|chrome|chromium|Xorg|Xwayland|gnome-shell|mutter|plasmashell|kwin|electron|slack|discord"},
    "policy": {
        "idle_grace_s": 20,      # worker -> worker: o atual so cede depois de ocioso por tanto tempo
        "max_hold_s": 600,       # ...ou depois de tanto tempo no ar (no proximo instante ocioso)
        "min_dwell_s": 0,        # tempo minimo no ar antes de ceder a/para um root
        "max_queue": 64,
        "sse_keepalive_s": 10,
        "aux_timeout_s": 1800,   # pedido auxiliar do root que nunca viu o root carregado falha depois disso
        "ready_poll_s": 0.1,     # intervalo do GET de readiness enquanto o backend carrega
        # Teto de clock das GPUs (MHz) enquanto um modelo (LLM ou voz) esta no ar; 0 desliga. Precisa do
        # helper de root instalado por bin/install-gpu-clock.sh. Ver orq/gpuclock.py.
        "gpu_clock_cap_mhz": 0,
        "gpu_clock_helper": "/usr/local/sbin/orq-gpu-clock",
        # Reserva da GPU para jobs de fora (assets 3D/texturas): o LLM sai da GPU, os pedidos novos esperam
        # na fila ate a reserva acabar; ela expira sozinha depois de gpu_lease_max_s.
        "gpu_lease_max_s": 1800,
        "gpu_lease_wait_s": 900,  # quanto o pedido de reserva espera os pedidos em voo acabarem
    },
    # Guarda de memoria: so observa (status.memory, evento mem_warn) e NUNCA descarrega o modelo por RAM
    # baixa (29/11/2026: a descarga matava as conversas guardadas em RAM pelo engine). `critical_gib`,
    # `critical_for_s` e `psi_full_avg10` so definem o nivel "critical" do status. Nos modelos com
    # `ram_guard: true` ela ainda vigia o motor: se o earlyoom/kernel matar so o filho, derruba o resto
    # (engine_lost) e o proximo load usa `profile_lowram` por `lowram_hold_s`.
    "memory_guard": {
        "enabled": True,
        "interval_s": 1.0,
        "warn_gib": 5.0,
        "critical_gib": 2.5,
        "critical_for_s": 3.0,
        "psi_full_avg10": 10.0,
        "lowram_hold_s": 1800,      # depois de uma descarga, o perfil leve vale por tanto tempo
        "lowram_below_gib": 16.0,   # no load, MemAvailable abaixo disto ja escolhe o perfil leve
        "kill_timeout_s": 10,       # SIGTERM -> SIGKILL
        "engine_min_gib": 1.0,      # descendente com mais RSS que isso e o "motor" vigiado (engine_lost)
        "warn_every_s": 60,
        "meminfo_path": "/proc/meminfo",
        "psi_path": "/proc/pressure/memory",
    },
    # Pre-leitura dos GGUFs (modelos com `prefetch: true`): no load, threads leem o arquivo a frente do
    # llama (que le numa thread so); com um modelo no ar, o `prewarm` le o provavel proximo (root <-> worker)
    # para o cache de pagina e tira do cache o arquivo do modelo atual, que ja esta na VRAM.
    "prefetch": {
        "enabled": True,
        "threads": 4,
        "chunk_mib": 8,
        "reserve_gib": 4,          # nunca encher o cache alem de MemAvailable - reserve
        "prewarm": True,
        "prewarm_threads": 2,
        "prewarm_delay_s": 2.0,
    },
    "telemetry": {
        "sample_interval_s": 2.0,      # VRAM/uso/temperatura/potencia + RAM
        "samples_retention_days": 14,
        "history_retention_days": 0,   # requests/swaps/timeline; 0 = guarda tudo (para o "all time")
    },
    "omp": {
        "stats_db": "~/.omp/stats.db",
        "sessions_dir": "~/.omp/agent/sessions",
    },
    # Voz local na porta 8998 (exclusiva com o LLM). `backends` no config.yaml
    # mapeia personaplex|turnbased|nemotron para scripts proprios; o formato
    # flat antigo (script/health_path/pid_file) continua aceito.
    "personaplex": {
        "enabled": False,
        "script": "tools/personaplex-run.sh",
        "host": "127.0.0.1",
        "port": 8998,
        "health_path": "/",
        "pid_file": "~/.local/state/orquestrator/personaplex.pid",
        "default_backend": "personaplex",
        "start_timeout_s": 260,
        "stop_timeout_s": 120,
    },
}
MODEL_DEFAULTS = {
    "tier": "worker",            # root: ceder/tomar a vez na hora; worker: sticky (idle_grace_s)
    "max_inflight": 1,
    "ready_path": "/v1/models",
    "ready_contains": None,      # substring que a resposta do ready_path precisa conter (ex.: '"loading":false')
    "ready_settle_s": 0.0,       # espera depois do ready_path antes de mandar o primeiro chat
    "ready_timeout_s": 300,
    "stop_timeout_s": 60,
    "ready_probe_chat": False,   # alem de ready_path, exige um chat de 1 token com 200
    "idle_unload_s": None,       # descarrega depois de tanto tempo ocioso (None = nunca)
    # Descarta o pedido duplicado do opencode (mesma sessao, <250 ms depois, uma mensagem a menos): responde vazio
    # na hora, sem fila e sem tocar no motor (orq/dupguard.py; evento dup_dropped).
    "dup_guard": False,
    # Pedido "auxiliar" (titulo, resumo, ghost text...: sem `tools` e com max_tokens <= aux_max_tokens) de um
    # modelo root NAO tira a vez de um worker: espera o root ser carregado por um pedido de verdade.
    # Sem isso, cada chamada auxiliar no meio de uma tarefa do coder forcaria duas trocas de GPU.
    "aux_defer": None,           # None = ligado so para tier root
    "aux_max_tokens": 2048,
    "env": {},
    "env_unset": [],
    "cwd": None,
    "ram_guard": False,          # a guarda de memoria vigia o motor deste modelo (engine_lost)
    "profile_lowram": None,      # perfil (`--profile`) usado depois de o motor morrer por RAM
    # None: nao grava nada (herda do agendador). Era 900, o que fazia o earlyoom/kernel escolherem o modelo
    # primeiro e perder o cache dele; agora o earlyoom evita os motores (tools/earlyoom.default).
    "oom_score_adj": None,
    "alias_served_name": True,   # False: o served_name nao vira alias (modelos que repetem o de outro)
    "prefetch": False,           # pre-leitura paralela dos arquivos do modelo no load e no prewarm
    "prefetch_paths": None,      # arquivos a pre-ler (padrao: os GGUFs do cmd); ex.: o experts.bin do coder
    "prewarm": True,             # pode ser pre-aquecido (com prefetch); o coder nao: piora load e decode (20/11)
    # Tool call que vaza como texto (`<tool_call><function=...>` no content, finish=stop): resgata o XML ou
    # refaz o pedido ate N vezes com uma mensagem corretiva. So Qwen coder no Strata (orq/leakguard.py).
    "leak_retries": 0,
    # Formato do vazamento (orq/leakguard.py LEAK_FORMATS): qwen (`<function=...>`) ou glm (GLM-5.3 no Maya:
    # `<tool_call>nome<arg_key>...`, `<tool_call>nome({...})`; cita a tag sem ser chamada -> sai como texto).
    "leak_format": "qwen",
    # Cache de KV em disco (orq/kvcache.py): so para backends llama-server com -np 1 e max_inflight 1.
    # {enabled, dir, max_gib, ttl_h, min_tokens, slack_tokens, prefill_tps, io_gib_s, add_special}
    "kv_disk_cache": None,
}


class BackendError(RuntimeError):
    pass


class LeaseBusy(RuntimeError):
    """A GPU nao pode ser reservada agora (outra reserva, voz que nao para, LLM ocupado demais)."""


class QueueFull(RuntimeError):
    pass


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _resolve_voice_backend(name: str, backend: dict, config_dir: Path,
                           state_dir: Path) -> dict:
    """Resolve script/pid paths of one voice backend relative to the config."""
    b = dict(backend or {})
    script = Path(os.path.expanduser(str(b.get("script") or f"tools/{name}-run.sh")))
    if not script.is_absolute():
        script = config_dir / script
    b["script"] = str(script)
    pid = Path(os.path.expanduser(str(b.get("pid_file") or state_dir / f"{name}.pid")))
    if not pid.is_absolute():
        pid = config_dir / pid
    b["pid_file"] = str(pid)
    health = str(b.get("health_path") or "/")
    b["health_path"] = health if health.startswith("/") else "/" + health
    b["start_timeout_s"] = float(b.get("start_timeout_s") or 300)
    b["stop_timeout_s"] = float(b.get("stop_timeout_s") or 120)
    b["enabled"] = bool(b.get("enabled", True))
    return b


def load_config(path: str) -> dict:
    raw = yaml.safe_load(Path(path).read_text()) or {}
    cfg = _merge(DEFAULTS, {k: v for k, v in raw.items() if k != "models"})
    cfg["config_path"] = str(Path(path).expanduser().resolve())
    cfg["state_dir"] = os.path.expanduser(cfg["state_dir"])
    config_dir = Path(cfg["config_path"]).parent
    state_dir = Path(cfg["state_dir"])
    plex = cfg["personaplex"]

    # Registry of voice backends sharing the same host:port. The old flat
    # format (`script`, `health_path`, `pid_file`) is still accepted as a
    # single backend, so tests and old configs keep working.
    if isinstance(plex.get("backends"), dict) and plex["backends"]:
        plex["backends"] = {
            str(name): _resolve_voice_backend(str(name), item, config_dir, state_dir)
            for name, item in plex["backends"].items() if isinstance(item, dict)
        }
        default = str(plex.get("default_backend") or "").strip()
        if default not in plex["backends"]:
            default = next(iter(plex["backends"]))
        plex["default_backend"] = default
        # Legacy top-level fields mirror the default backend.
        d = plex["backends"][default]
        for key in ("script", "health_path", "pid_file", "start_timeout_s", "stop_timeout_s"):
            plex[key] = d[key]
    else:
        plex["default_backend"] = "personaplex"
        flat = _resolve_voice_backend("personaplex", plex, config_dir, state_dir)
        for key in ("script", "health_path", "pid_file", "start_timeout_s", "stop_timeout_s"):
            plex[key] = flat[key]

    # Legacy env overrides apply to the default backend when a registry exists.
    env_over = {
        "PERSONAPLEX_SCRIPT": "script",
        "PERSONAPLEX_HOST": "host",
        "PERSONAPLEX_PORT": "port",
        "PERSONAPLEX_HEALTH_PATH": "health_path",
        "PERSONAPLEX_PID_FILE": "pid_file",
        "PERSONAPLEX_DEFAULT_BACKEND": "default_backend",
    }
    target = None
    if isinstance(plex.get("backends"), dict):
        dname = plex.get("default_backend")
        target = plex["backends"].get(dname)
    for env, key in env_over.items():
        value = os.environ.get(env)
        if not value:
            continue
        if key in ("host", "port", "default_backend"):
            plex[key] = int(value) if key == "port" else value
            if key == "default_backend" and isinstance(plex.get("backends"), dict):
                target = plex["backends"].get(value)
        elif target is not None:
            target[key] = value
            if key in ("script", "health_path", "pid_file"):
                target.update(_resolve_voice_backend(target.get("name", ""), target,
                                                     config_dir, state_dir))
        else:
            plex[key] = value
    if target is not None:
        for key in ("script", "health_path", "pid_file", "start_timeout_s", "stop_timeout_s"):
            if key in target:
                plex[key] = target[key]
    cfg["models"] = {}
    for mid, m in (raw.get("models") or {}).items():
        m = _merge(MODEL_DEFAULTS, m)
        if m["tier"] not in ("root", "worker"):
            raise SystemExit(f"{mid}: tier deve ser root ou worker")
        if not m.get("cmd") or not m.get("port"):
            raise SystemExit(f"{mid}: cmd e port sao obrigatorios")
        if m["aux_defer"] is None:
            m["aux_defer"] = m["tier"] == "root"
        if kv_settings(m) and m["max_inflight"] != 1:
            raise SystemExit(f"{mid}: kv_disk_cache exige max_inflight: 1 (um slot)")
        if m["leak_format"] not in LEAK_FORMATS:
            raise SystemExit(f"{mid}: leak_format deve ser um de {', '.join(LEAK_FORMATS)}")
        m.setdefault("served_name", mid)
        m["aliases"] = list(m.get("aliases") or [])
        cfg["models"][mid] = m
    if not cfg["models"]:
        raise SystemExit("nenhum modelo em `models:`")
    return cfg


def render_cmd(mid: str, m: dict) -> list[str]:
    subs = {"{port}": str(m["port"]), "{name}": m["served_name"], "{id}": mid}
    out = []
    for a in m["cmd"]:
        a = str(a)
        for k, v in subs.items():
            a = a.replace(k, v)
        out.append(os.path.expandvars(os.path.expanduser(a)))
    kv = kv_settings(m)
    if kv and "--slot-save-path" not in out:
        out += ["--slot-save-path", kv["dir"].rstrip("/") + "/"]
    return out


# Flags que definem o formato do KV gravado: mudando uma delas, os arquivos antigos nao servem mais.
_KV_KEY_FLAGS = {"-m", "--mmproj", "-ctk", "--cache-type-k", "-ctv", "--cache-type-v", "-c", "--ctx-size",
                 "-ub", "--ubatch-size", "-b", "--batch-size", "-np", "--parallel", "-fa", "--flash-attn",
                 "--swa-full"}


def kv_cache_key(cmd: list[str]) -> str:
    parts = [f"{a}={cmd[i + 1]}" for i, a in enumerate(cmd[:-1]) if a in _KV_KEY_FLAGS]
    return cache_key(parts, [Path(cmd[0]), *model_files(cmd)])


def _miro_json_object(text: str) -> dict | None:
    candidate = text.strip()
    try:
        value = json.loads(candidate)
        if isinstance(value, dict):
            return value
    except (TypeError, ValueError):
        pass
    start = candidate.find("{")
    if start < 0:
        return None
    # O Miro as vezes fecha o objeto com chaves extras (ou deixa o texto do
    # <tools> em volta). raw_decode pega o primeiro objeto valido.
    try:
        value, _ = json.JSONDecoder().raw_decode(candidate[start:])
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _miro_xml_block(content: str) -> tuple[str, int, int] | None:
    """Acha um bloco de tool mesmo com tags de fechamento trocadas.

    Exemplo real: <use_mcp_tool> ... </tool_call>. Tambem aceita bloco truncado
    sem fechamento. Devolve (texto interno, inicio, fim) ou None.
    """
    starts = []
    for tag in ("<use_mcp_tool>", "<tool_call>"):
        index = content.find(tag)
        if index >= 0:
            starts.append((index, tag))
    if not starts:
        return None
    start, tag = min(starts)
    inner_start = start + len(tag)
    closers = ("</use_mcp_tool>", "</tool_call>", "</tools>")
    found = [(content.find(closer, inner_start), closer) for closer in closers]
    found = [(index, closer) for index, closer in found if index >= 0]
    if found:
        end, closer = min(found)
        return content[inner_start:end], start, end + len(closer)
    return content[inner_start:], start, len(content)


def _resolve_miro_tool(available: dict, candidates: list[str]) -> dict | None:
    """Casa o nome que o Miro escreveu com uma tool real.

    No formato MCP o Miro separa `<server_name>` de `<tool_name>`, mas no opencode as tools sao planas: ele ja pôs o
    nome certo em `server_name` (e inventou `tool_name`), ou escreveu `academic_search` para `academicsearch`.
    Tenta cada candidato exato e depois sem pontuacao/caixa; um nome realmente inventado (`models`) nao casa.
    """
    def squash(text: str) -> str:
        return re.sub(r"[^a-z0-9]", "", text.lower())

    candidates = [c.strip() for c in candidates if c and c.strip()]
    for candidate in candidates:
        if candidate.lower() in available:
            return available[candidate.lower()]
    squashed = {squash(key): fn for key, fn in available.items()}
    for candidate in candidates:
        if squash(candidate) in squashed and squash(candidate):
            return squashed[squash(candidate)]
    return None


def parse_miro_tool_content(content: str, tools: list) -> tuple[str, list[dict]]:
    """Extrai uma tool call dos formatos que o Miro emite no `content`.

    O modelo alterna entre <tool_call>, <use_mcp_tool> (formato MCP em que foi
    treinado) e, ocasionalmente, um <tools> malformado com o JSON da funcao.
    Tags de fechamento trocadas, argumentos em `parameters.properties` e
    `query`/`q` tambem sao aceitos; o llama.cpp so converte o primeiro formato.
    """
    if not isinstance(content, str) or not content.strip():
        return content, []
    available = {}
    for tool in tools or []:
        function = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            available[function["name"].lower()] = function
    if not available:
        return content, []

    name = ""
    server = ""
    arguments: object = {}
    cleaned = content
    block = _miro_xml_block(content)
    if block:
        raw, start, end = block
        cleaned = (content[:start] + content[end:]).strip()
        name = (re.search(r"<tool_name>(.*?)(?:</tool_name>|</[^>]+>|$)", raw, re.S) or [None, ""])[1].strip()
        server = (re.search(r"<server_name>(.*?)(?:</server_name>|</[^>]+>|$)", raw, re.S) or [None, ""])[1].strip()
        if not name:
            name = server
        raw_args = (re.search(r"<arguments>(.*?)(?:</arguments>|</[^>]+>|$)", raw, re.S) or [None, ""])[1]
        arguments = _miro_json_object(raw_args) or {}
        if not arguments:
            parsed = _miro_json_object(raw)
            if parsed:
                function = parsed.get("function") if isinstance(parsed.get("function"), dict) else parsed
                name = name or str(function.get("name") or "")
                arguments = function.get("arguments") or function.get("parameters") or {}
        if not name:
            parsed = _miro_json_object(raw)
            if parsed:
                function = parsed.get("function") if isinstance(parsed.get("function"), dict) else parsed
                name = str(function.get("name") or "")
                arguments = function.get("arguments") or {}
    else:
        # Saida malformada observada: <tools>{"type":"function","function":{...}}</tool_call>
        parsed = _miro_json_object(content)
        if parsed and ("function" in parsed or "arguments" in parsed):
            function = parsed.get("function") if isinstance(parsed.get("function"), dict) else parsed
            name = str(function.get("name") or "")
            arguments = function.get("arguments")
            if arguments is None:
                # Saida malformada do Miro: ele reusa o schema da tool e
                # coloca os valores em function.parameters.properties.
                params = function.get("parameters")
                if isinstance(params, dict) and isinstance(params.get("properties"), dict):
                    arguments = params["properties"]
                else:
                    arguments = params or {}
            if name:
                cleaned = ""

    function = _resolve_miro_tool(available, [name, server, f"{server}_{name}" if server and name else ""])
    if not function and name.lower() in {"google_search", "search", "web_search", "search_web"}:
        function = available.get("search_web")
    if not function and len(available) == 1 and name:
        function = next(iter(available.values()))
    if not function:
        return content, []
    mapped = str(function.get("name") or name)
    if isinstance(arguments, str):
        arguments = _miro_json_object(arguments) or {}
    if not isinstance(arguments, dict):
        arguments = {}
    arguments = normalize_arguments_for_schema(function, arguments)
    if "<use_mcp_tool>" in cleaned or "<tool_call>" in cleaned or "<tools>" in cleaned:
        cleaned = ""
    call = {
        "id": f"call_{uuid.uuid4().hex[:24]}",
        "type": "function",
        "function": {"name": mapped, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }
    return cleaned, [call]


def normalize_arguments_for_schema(function: dict, arguments: dict) -> dict:
    """Adapta os nomes que o Miro inventa ao JSON Schema da tool real.

    O mesmo `search_web` tem `query` no Open WebUI e `objective`/`search_queries`
    no OpenDots. O Miro usa os nomes do treino; traduzimos para o schema
    anunciado e removemos chaves que o executor Python nao aceita.
    """
    parameters = function.get("parameters") if isinstance(function, dict) else None
    properties = parameters.get("properties") if isinstance(parameters, dict) else None
    if not isinstance(properties, dict) or not properties:
        return arguments
    out = dict(arguments)
    if "query" in properties and "query" not in out:
        query = out.get("objective") or out.get("q")
        if not query:
            queries = out.get("search_queries")
            if isinstance(queries, list) and queries:
                query = queries[0]
            elif isinstance(queries, str):
                query = queries
        if query:
            out["query"] = str(query)
    if "objective" in properties and "objective" not in out:
        query = out.get("query") or out.get("q")
        if query:
            out["objective"] = str(query)
    if "search_queries" in properties and "search_queries" not in out:
        query = out.get("query") or out.get("q")
        if query:
            out["search_queries"] = [str(query)]
    additional = parameters.get("additionalProperties")
    if additional is not True:
        out = {key: value for key, value in out.items() if key in properties}
    return out


def normalize_miro_payload(payload: dict, tools: list, requested_model: str) -> dict:
    for choice in payload.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if not isinstance(message, dict) or message.get("tool_calls"):
            if isinstance(message, dict) and message.get("tool_calls"):
                choice["finish_reason"] = choice.get("finish_reason") or "tool_calls"
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        cleaned, calls = parse_miro_tool_content(content, tools)
        if calls:
            message["content"] = cleaned
            message["tool_calls"] = calls
            choice["finish_reason"] = "tool_calls"
    if isinstance(payload, dict):
        payload["model"] = requested_model
    return payload


def miro_sse_stream(payload: dict, requested_model: str):
    def chunks():
        choice = (payload.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        base = {
            "id": payload.get("id") or f"chatcmpl-miro-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion.chunk",
            "created": int(payload.get("created") or time.time()),
            "model": requested_model,
        }
        calls = message.get("tool_calls") or []
        content = message.get("content")
        if calls:
            normalized = []
            for index, call in enumerate(calls):
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                args = function.get("arguments")
                if not isinstance(args, str):
                    args = json.dumps(args or {}, ensure_ascii=False)
                normalized.append({
                    "index": index,
                    "id": call.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                    "type": "function",
                    "function": {"name": function.get("name") or "", "arguments": args},
                })
            yield "data: " + json.dumps({
                **base,
                "choices": [{
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        **({"content": content} if content else {}),
                        "tool_calls": normalized,
                    },
                    "finish_reason": None,
                }],
            }, ensure_ascii=False) + "\n\n"
            yield "data: " + json.dumps({
                **base,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            }, ensure_ascii=False) + "\n\n"
        else:
            yield "data: " + json.dumps({
                **base,
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": content or ""},
                    "finish_reason": None,
                }],
            }, ensure_ascii=False) + "\n\n"
            yield "data: " + json.dumps({
                **base,
                "choices": [{"index": 0, "delta": {}, "finish_reason": choice.get("finish_reason") or "stop"}],
            }, ensure_ascii=False) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        chunks(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def force_sampling(body: dict, sampling: dict | None) -> dict:
    """Aplica o `sampling:` do modelo em TODO request, por cima do que o cliente mandou.

    Os flags `--temp/--top-k/...` do `cmd` so valem quando o request nao traz o campo; clientes
    como omp/opencode costumam mandar `temperature`/`top_p` proprios e vencem o servidor. Aqui o
    valor do config.yaml e imposto. Chaves usam os nomes do corpo do llama-server (`temperature`,
    `top_k`, `top_p`, `min_p`, `repeat_penalty`). Devolve um body novo; nao muta o original.
    """
    if not sampling:
        return body
    return {**body, **sampling}


# Campos que o llama-server le para limitar saida ou raciocinio; `unlimited_thinking` os remove.
_LIMIT_KEYS = ("max_completion_tokens", "reasoning_effort", "reasoning_budget_tokens",
               "thinking_budget_tokens", "reasoning_budget_message", "reasoning_control")


def force_unlimited_thinking(body: dict, on: bool) -> dict:
    """Saida ilimitada e thinking ligado, sem effort nem budget, em todo request.

    Recomendacao do card do GLB-3D-Coder: `max_tokens` -1 (respostas de ~20K, ate 72K; um teto de
    8K corta no meio do raciocinio ou do HTML) e thinking sempre ligado, sem `reasoning_effort` nem
    budget de thinking. No llama-server `n_predict` vence `max_tokens`, entao os dois vao em -1;
    `max_completion_tokens` sai (opencode manda 65536 la); `reasoning_effort: "none"` desligaria o
    thinking e tambem sai. Os outros `chat_template_kwargs` do cliente sao preservados. Os limites
    de contexto e de recursos do runtime continuam valendo. Devolve um body novo; nao muta o original.
    """
    if not on:
        return body
    out = {k: v for k, v in body.items() if k not in _LIMIT_KEYS}
    kwargs = body.get("chat_template_kwargs")
    kwargs = dict(kwargs) if isinstance(kwargs, dict) else {}
    kwargs["enable_thinking"] = True
    kwargs.pop("reasoning_effort", None)
    out.update(max_tokens=-1, n_predict=-1, chat_template_kwargs=kwargs)
    return out


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return ""


def force_system_prompt(body: dict, prompt: str | None, keep_marker: str | None = None) -> dict:
    """Impoe o `system_prompt:` do modelo: o system do request vira EXATAMENTE esse texto.

    Clientes de agente (opencode) mandam um system proprio, enorme e voltado a tools, e ainda anexam
    ao do agente um bloco "# Your Model / <env> / worktree" (medido no 2.3.0, ~840 caracteres). O
    card do modelo diz que o system prompt e o unico andaime, entao tudo isso sai. Excecao: se o texto
    do cliente e o prompt seguido de um sufixo que comeca com `keep_marker` (um driver externo manda
    o prompt do card + "HARNESS: ..."), esse system e mantido. Devolve um body novo; nao muta o original.
    """
    prompt = (prompt or "").strip()
    messages = body.get("messages")
    if not prompt or not isinstance(messages, list):
        return body
    roles = ("system", "developer")
    sys_msgs = [m for m in messages if isinstance(m, dict) and m.get("role") in roles]
    content = prompt
    if len(sys_msgs) == 1 and messages and messages[0] is sys_msgs[0]:
        text = _content_text(sys_msgs[0].get("content")).strip()
        rest = text[len(prompt):].lstrip() if text.startswith(prompt) else None
        if rest == "" or (rest is not None and keep_marker and rest.startswith(keep_marker)):
            if isinstance(sys_msgs[0].get("content"), str) and text == sys_msgs[0]["content"].strip():
                return body
            content = text
    kept = [m for m in messages if not (isinstance(m, dict) and m.get("role") in roles)]
    return {**body, "messages": [{"role": "system", "content": content}, *kept]}


_TOOL_KEYS = ("tools", "tool_choice", "parallel_tool_calls", "functions", "function_call")


def force_drop_tools(body: dict, on: bool) -> dict:
    """Tira as definicoes de tools do request (`drop_tools: true`).

    O modelo nao chama tools (o card nao as cobre) e o template Qwen, quando recebe `tools`, poe
    "# Tools" + instrucoes de function-call ANTES do system prompt do card (o opencode manda 11-13 tools:
    3.560 tokens de prompt para uma tarefa de ~700). Devolve um body novo; nao muta o original.
    """
    if not on or not any(k in body for k in _TOOL_KEYS):
        return body
    return {k: v for k, v in body.items() if k not in _TOOL_KEYS}


def inject_tool_prompt(body: dict, prompt: str) -> dict:
    """Acrescenta o formato de tool call do modelo ao system prompt.

    Alguns modelos (MiroThinker) foram treinados no formato MCP e ignoram o
    template OpenAI do llama.cpp quando ha tools, devolvendo XML cru no
    `content`. O reforco so entra quando a request realmente tem tools e nao
    altera requests sem tools. Devolve um body novo; nao muta o original.
    """
    prompt = (prompt or "").strip()
    if not prompt or not body.get("tools"):
        return body
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        messages = [{"role": "system", "content": prompt}]
    else:
        messages = [dict(m) if isinstance(m, dict) else m for m in messages]
        index = next(
            (i for i, m in enumerate(messages)
             if isinstance(m, dict) and m.get("role") == "system"),
            None,
        )
        if index is None:
            messages.insert(0, {"role": "system", "content": prompt})
        else:
            message = messages[index]
            content = message.get("content")
            if isinstance(content, str) and prompt in content:
                return body
            if isinstance(content, str):
                message["content"] = f"{content.rstrip()}\n\n{prompt}" if content.strip() else prompt
            elif isinstance(content, list):
                message["content"] = [*content, {"type": "text", "text": prompt}]
            else:
                message["content"] = prompt
    return {**body, "messages": messages}


def gpu_busy(ignore_re: str = "") -> tuple[int, list[str]] | None:
    """VRAM usada por processos de computacao que nao casam com `ignore_re`: (MiB, ["pid nome MiB"]).
    None = sem nvidia-smi."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=15)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    skip = re.compile(ignore_re) if ignore_re else None
    total, who = 0, []
    for line in r.stdout.splitlines():
        pid, _, rest = line.partition(",")
        name, _, mem = rest.rpartition(",")   # o nome pode conter virgulas; a memoria e o ultimo campo
        if not mem.strip().isdigit() or (skip and skip.search(name)):
            continue
        total += int(mem)
        who.append(f"{pid.strip()} {name.strip()[:40]} {mem.strip()}MiB")
    return total, who


GIB = 1024 ** 3


def parse_meminfo(text: str) -> dict[str, int]:
    """/proc/meminfo -> {campo: bytes}."""
    out = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[key.strip()] = int(parts[0]) * (1024 if len(parts) > 1 and parts[1] == "kB" else 1)
    return out


def parse_psi(text: str) -> dict[str, dict[str, float]]:
    """/proc/pressure/memory -> {"some": {"avg10": ...}, "full": {...}}."""
    out: dict[str, dict[str, float]] = {}
    for line in text.splitlines():
        kind, *fields = line.split()
        vals = {}
        for f in fields:
            k, _, v = f.partition("=")
            with contextlib.suppress(ValueError):
                vals[k] = float(v)
        out[kind] = vals
    return out


class MemGuard:
    """Nivel de memoria (ok | warn | critical) a partir de amostras; sem I/O, para testar."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.hot_since: float | None = None

    def observe(self, now: float, avail_gib: float, psi_full_avg10: float | None = None) -> str:
        c = self.cfg
        hot = avail_gib < c["critical_gib"] or (
            psi_full_avg10 is not None and psi_full_avg10 >= c["psi_full_avg10"]
            and avail_gib < c["warn_gib"])
        if hot:
            if self.hot_since is None:
                self.hot_since = now
            return "critical" if now - self.hot_since >= c["critical_for_s"] else "warn"
        self.hot_since = None
        return "warn" if avail_gib < c["warn_gib"] else "ok"

    def reset(self):
        self.hot_since = None


def lowram_cmd(cmd: list[str], profile: str) -> list[str] | None:
    """O mesmo cmd com o valor de `--profile` trocado; None se nao ha `--profile`."""
    if "--profile" not in cmd:
        return None
    i = cmd.index("--profile")
    if i + 1 >= len(cmd):
        return None
    return [*cmd[:i + 1], profile, *cmd[i + 2:]]


# O shell grava o oom_score_adj em si mesmo e faz exec: mesmo PID, e todo filho herda o valor.
_OOM_WRAPPER = 'echo "$0" 2>/dev/null >/proc/self/oom_score_adj; exec "$@"'


def wrap_oom(cmd: list[str], adj) -> list[str]:
    if adj is None:
        return cmd
    return ["/bin/sh", "-c", _OOM_WRAPPER, str(int(adj)), *cmd]


def model_files(cmd: list[str]) -> list[Path]:
    """GGUFs do cmd, na ordem em que aparecem (o llama carrega o -m antes do --mmproj)."""
    out: list[Path] = []
    for a in cmd:
        p = Path(a)
        if p.suffix == ".gguf" and p.is_absolute() and p.is_file() and p not in out:
            out.append(p)
    return out


def prefetch_files(paths: list[Path], threads: int = 4, chunk: int = 8 << 20, budget: int | None = None,
                   stop: threading.Event | None = None) -> int:
    """Le os arquivos para o cache de pagina com varias threads em blocos intercalados.

    Medido em 20/11/2026: o loader do llama le a ~0,9 GB/s (uma thread); com 4 threads o NVMe entrega
    ~1,6 GB/s (limite do slot PCIe 2.0 x4). Rodando junto com o load, o llama acha as paginas no cache.
    Para em `budget` bytes ou quando `stop` for setado. Devolve os bytes lidos."""
    done = 0
    lock = threading.Lock()
    for path in paths:
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if budget is not None:
            size = min(size, max(0, budget - done))
        if size <= 0:
            break
        nxt = [0]

        def worker():
            nonlocal done
            buf = bytearray(chunk)
            try:
                fd = os.open(path, os.O_RDONLY)
            except OSError:
                return
            try:
                while not (stop and stop.is_set()):
                    with lock:
                        off = nxt[0]
                        nxt[0] += chunk
                    if off >= size:
                        return
                    n = os.preadv(fd, [buf], off)
                    with lock:
                        done += n
                    if n <= 0:
                        return
            finally:
                os.close(fd)

        ths = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, threads))]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        if stop and stop.is_set():
            break
    return done


def drop_cache(paths: list[Path]) -> None:
    """Tira os arquivos do cache de pagina (paginas mapeadas por algum processo ficam)."""
    for path in paths:
        with contextlib.suppress(OSError):
            fd = os.open(path, os.O_RDONLY)
            try:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            finally:
                os.close(fd)


def _largest_child(pid: int, min_bytes: int = GIB) -> int | None:
    """PID do descendente com mais RSS (o motor que segura a RAM, ex.: strata-host), se passar de min_bytes."""
    best, best_rss = None, min_bytes
    try:
        kids = psutil.Process(pid).children(recursive=True)
    except psutil.Error:
        return None
    for k in kids:
        with contextlib.suppress(psutil.Error):
            rss = k.memory_info().rss
            if rss > best_rss:
                best, best_rss = k.pid, rss
    return best


def _pid_alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def _tree_pids(pid: int) -> list[psutil.Process]:
    try:
        p = psutil.Process(pid)
        return [p] + p.children(recursive=True)
    except psutil.Error:
        return []


class Waiter:
    __slots__ = ("model", "t0", "fut", "granted", "closed", "aux", "trace")

    def __init__(self, model: str, aux: bool = False, trace: RequestTrace | None = None):
        self.model = model
        self.aux = aux
        self.trace = trace
        self.t0 = time.monotonic()
        self.fut: asyncio.Future = asyncio.get_running_loop().create_future()
        # evita "exception never retrieved" quando o cliente some antes de ler o resultado
        self.fut.add_done_callback(lambda f: f.cancelled() or f.exception())
        self.granted = False
        self.closed = False


class Scheduler:
    def __init__(self, cfg: dict, store: Store | None = None):
        self.cfg = cfg
        self.models: dict = cfg["models"]
        self.pol: dict = cfg["policy"]
        self.store = store
        self.state_dir = Path(cfg["state_dir"])
        self.config_dir = Path(cfg.get("config_path") or Path.cwd()).parent
        (self.state_dir / "logs").mkdir(parents=True, exist_ok=True)
        self.events_path = self.state_dir / "events.jsonl"
        self.pidfile = self.state_dir / "backend.json"
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10.0))
        self.alias: dict[str, str] = {}
        for mid, m in self.models.items():
            names = [mid, m["served_name"], *m["aliases"]] if m["alias_served_name"] else [mid, *m["aliases"]]
            for n in names:
                self.alias[n] = mid
        # estado
        self.state = "stopped"          # stopped | starting | ready | stopping
        self.current: str | None = None
        self.loaded_params: dict[str, dict] = {}   # valores com que cada backend subiu
        self.proc: asyncio.subprocess.Process | None = None
        self.inflight = {mid: 0 for mid in self.models}
        self.waiters: list[Waiter] = []
        self.ready_since = 0.0
        self.last_idle = time.monotonic()
        self.want_stop = False
        self.dup_guard = DupGuard()
        self.swaps: list[dict] = []
        self._last_stop_model: str | None = None
        self._last_stop_s: float | None = None
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self.gpu_clock = GpuClock(self.pol["gpu_clock_cap_mhz"], self.pol["gpu_clock_helper"], self.emit)
        # reserva da GPU para um job de fora (gpu_lease): com ela pedida, o LLM atual sai quando ficar ocioso e
        # nenhum sobe ate ela acabar; want_start recarrega quem saiu, sem esperar um pedido
        self.lease: dict | None = None
        self.want_start: str | None = None
        # guarda de memoria
        self.mg_cfg: dict = cfg["memory_guard"]
        self.memguard = MemGuard(self.mg_cfg)
        self.mem: dict = {"available_gib": None, "psi_full_avg10": None, "level": "ok"}
        self.low_ram_until = 0.0
        self.ram_kill: dict | None = None
        self.loaded_profile: str | None = None
        self._last_mem_warn = 0.0
        self._mem_task: asyncio.Task | None = None
        self._engine: tuple[int, int] | None = None   # (pid do backend, pid do motor que segura a RAM)
        # pre-leitura
        self.pf_cfg: dict = cfg["prefetch"]
        self._prewarm_stop: threading.Event | None = None
        self._last_worker: str | None = None
        self.prewarm_info: dict | None = None
        self.personaplex = PersonaPlexManager(cfg.get("personaplex") or {}, self)
        self.kv: dict[str, KVDiskCache] = {}
        for mid, m in self.models.items():
            kv = kv_settings(m)
            if not kv:
                continue
            with contextlib.suppress(Exception):
                cmd = render_cmd(mid, m)
                c = KVDiskCache(
                    mid=mid, base_url=f"http://127.0.0.1:{m['port']}", client=self.client,
                    directory=Path(kv["dir"]), key=kv_cache_key(cmd), emit=self.emit,
                    max_bytes=int(kv["max_gib"] * GIB), ttl_s=kv["ttl_h"] * 3600,
                    min_tokens=kv["min_tokens"], slack_tokens=kv["slack_tokens"],
                    prefill_tps=kv["prefill_tps"], io_bytes_per_s=kv["io_gib_s"] * GIB,
                    add_special=kv["add_special"])
                c.scan()
                self.kv[mid] = c
                self.emit("kv_cache_ready", model=mid, key=c.key, files=len(c.files),
                          gib=round(c.total_bytes() / GIB, 2), dir=str(c.directory))
        if self.store is not None:
            cons = cfg.get("consultants") or {}
            with contextlib.suppress(Exception):
                self.store.seed_consultants(cons.get("planners"), cons.get("reviewers"))

    # ---------------------------------------------------------------- eventos
    def emit(self, event: str, **kw):
        rec = {"ts": round(time.time(), 3), "event": event, **kw}
        with contextlib.suppress(Exception):
            with self.events_path.open("a") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"[orquestrator] {event} " + " ".join(f"{k}={v}" for k, v in kw.items()), flush=True)

    # ---------------------------------------------------------------- telemetria
    def record_request(self, trace: RequestTrace):
        if self.store is not None:
            with contextlib.suppress(Exception):
                self.store.record_request(trace)

    def _timeline(self, model: str | None, state: str, reason: str = ""):
        if self.store is not None:
            with contextlib.suppress(Exception):
                self.store.record_timeline(model, state, reason)

    def _record_swap(self, **kw):
        if self.store is not None:
            with contextlib.suppress(Exception):
                self.store.record_swap(**kw)

    def local_planner_model(self) -> str:
        cons = self.cfg.get("consultants") or {}
        cfg_model = ((cons.get("planners") or {}).get("local") or {}).get("model")
        if cfg_model:
            return str(cfg_model)
        return "planner" if "planner" in self.models else next(iter(self.models), "")

    def local_planner_enabled(self) -> bool:
        if self.store is None:
            return True
        with contextlib.suppress(Exception):
            return self.store.is_consultant_enabled("planner", "local", True)
        return True

    # ---------------------------------------------------------------- API usada pelos handlers
    def resolve(self, name: str | None) -> str | None:
        if name is None and len(self.models) == 1:
            return next(iter(self.models))
        return self.alias.get(name or "")

    def is_aux(self, mid: str, body: dict) -> bool:
        m = self.models[mid]
        if not m["aux_defer"] or body.get("tools"):
            return False
        mt = body.get("max_tokens") or body.get("max_completion_tokens")
        return bool(mt) and mt <= m["aux_max_tokens"]

    def enqueue(self, mid: str, aux: bool = False, trace: RequestTrace | None = None) -> Waiter:
        if len(self.waiters) >= self.pol["max_queue"]:
            raise QueueFull()
        w = Waiter(mid, aux, trace)
        self.waiters.append(w)
        self._wake.set()
        return w

    def finish(self, w: Waiter):
        """Idempotente: devolve o slot (se concedido) ou desiste da fila."""
        if w.closed:
            return
        w.closed = True
        if w.granted:
            self.inflight[w.model] = max(0, self.inflight[w.model] - 1)
            if self.inflight[w.model] == 0 and self.current == w.model:
                self.last_idle = time.monotonic()
        else:
            if w in self.waiters:
                self.waiters.remove(w)
            if not w.fut.done():
                w.fut.cancel()
        self._wake.set()

    def upstream_url(self, mid: str, path: str = "/v1/chat/completions") -> str:
        return f"http://127.0.0.1:{self.models[mid]['port']}{path}"

    async def end_session(self, sess: str) -> bool:
        """Repassa ao engine no ar que a conversa `sess` acabou (POST /conversations/end do FRITTATA). Nunca levanta."""
        mid = self.current
        if mid is None or self.state != "ready":
            return False
        ended = False
        try:
            r = await self.client.post(self.upstream_url(mid, "/conversations/end"), json={"session": sess}, timeout=3)
            ended = r.status_code == 200 and r.json().get("ended") is True
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        self.emit("session_end", model=mid, ended=ended,
                  sess=hashlib.blake2s(sess.encode(), digest_size=4).hexdigest())
        return ended

    async def kv_before(self, mid: str, body: dict):
        """Cache de KV em disco do modelo (se ligado): restaura/grava o slot antes do pedido. Nunca levanta."""
        kv = self.kv.get(mid)
        if kv is not None and self.proc is not None and self.current == mid:
            await kv.before(body, self.proc.pid)

    async def _kv_flush(self, mid: str | None, reason: str):
        """Antes de descarregar o backend: grava o slot atual (a conversa que estava no ar)."""
        kv = self.kv.get(mid or "")
        if kv is None or reason in ("ram", "died", "start_failed"):
            return
        with contextlib.suppress(Exception):
            await asyncio.wait_for(kv.flush(), 180)

    def status(self) -> dict:
        now = time.monotonic()
        plex = self.personaplex.snapshot()
        return {
            "state": self.state, "current": self.current,
            "inflight": {k: v for k, v in self.inflight.items() if v},
            "idle_s": round(now - self.last_idle, 1) if self.state == "ready" else None,
            "hold_s": round(now - self.ready_since, 1) if self.state == "ready" else None,
            "waiting": [{"model": w.model, "age_s": round(now - w.t0, 1), "aux": w.aux} for w in self.waiters],
            "models": {k: {"tier": m["tier"], "max_inflight": m["max_inflight"], "port": m["port"]}
                       for k, m in self.models.items()},
            "policy": self.pol, "recent_swaps": self.swaps[-10:],
            "gpu_clock": self.gpu_clock.snapshot(),
            "gpu_lease": self.lease_snapshot(),
            "prewarm": self.prewarm_info,
            "kv_cache": {k: v.status() for k, v in self.kv.items()},
            "memory": {
                **self.mem, "guard": bool(self.mg_cfg["enabled"]),
                "low_ram_s_left": max(0, round(self.low_ram_until - now)),
                "loaded_profile": self.loaded_profile if self.current else None,
                "last_ram_kill": ({k: self.ram_kill[k] for k in ("model", "at", "available_gib")}
                                  if self.ram_kill else None),
            },
            "personaplex": plex,
            "voice": {
                "mode": "personaplex" if plex["running"] else "text",   # compatibilidade
                "active": plex["running"],
                "url": plex["url"],
                "swap": "exclusive",
                "backend": plex.get("backend"),
                "default_backend": plex.get("default_backend"),
                "backend_mode": (plex.get("backend_info") or {}).get("mode"),
                "protocol": (plex.get("backend_info") or {}).get("protocol"),
                "language": (plex.get("backend_info") or {}).get("language"),
                "tools": (plex.get("backend_info") or {}).get("tools"),
                "turn_based": (plex.get("backend_info") or {}).get("mode") == "turn-based",
                "backends": {
                    name: {"running": item.get("running"), "mode": item.get("mode"),
                           "enabled": item.get("enabled")}
                    for name, item in (plex.get("backends") or {}).items()
                },
            },
        }

    def update_model_params(self, mid: str, values: dict) -> bool:
        """Atualiza a definicao em memoria (vale no proximo load); nao toca no processo atual.

        Devolve True se o modelo esta/estava no ar e os novos valores so valem
        quando ele for carregado de novo. Nenhum request em voo e interrompido.
        """
        m = self.models.get(mid)
        if m is None:
            raise KeyError(f"modelo desconhecido: {mid}")
        new_m = apply_values_to_model(m, values, config_dir=self.config_dir)
        self.models[mid] = new_m
        self.cfg["models"][mid] = new_m
        return self.current == mid and self.state in ("ready", "starting", "stopping")

    # ---------------------------------------------------------------- ciclo de vida
    async def start(self):
        await self._reap_orphans()
        await self.gpu_clock.sync("startup")   # solta um teto deixado por uma execucao anterior
        self._task = asyncio.create_task(self._run(), name="scheduler")
        if self.mg_cfg["enabled"]:
            self._mem_task = asyncio.create_task(self._mem_guard_loop(), name="memguard")

    async def stop_idle_llm(self, reason: str = "personaplex", timeout: float = 180.0):
        """Para o LLM ocioso usando o proprio laco do agendador (sem recarregar).

        Chamado pelo gerenciador do PersonaPlex. Se houver pedido em voo ou na
        fila, levanta PersonaPlexBusy (o endpoint devolve 409).
        """
        if self.state == "stopped" and self.current is None:
            return
        deadline = time.monotonic() + timeout
        self.want_stop = True
        self._wake.set()
        while self.state != "stopped" or self.current is not None:
            inflight = sum(self.inflight.values())
            if inflight:
                raise PersonaPlexBusy(f"ha {inflight} pedido(s) de LLM em voo")
            if self.waiters:
                raise PersonaPlexBusy(f"ha {len(self.waiters)} pedido(s) de LLM na fila")
            if self.state == "starting":
                raise PersonaPlexBusy("o LLM ainda esta carregando")
            if self.state == "stopped" and self.current is None:
                return
            if time.monotonic() > deadline:
                self.want_stop = False
                raise PersonaPlexError(
                    f"o LLM nao parou em {int(timeout)}s (state={self.state} current={self.current})")
            self._wake.set()
            await asyncio.sleep(0.2)
        self.emit("llm_stopped_for_personaplex", reason=reason)

    # ---------------------------------------------------------------- reserva da GPU
    async def gpu_lease(self, holder: str = "job", max_s: float | None = None,
                        wait_s: float | None = None) -> dict:
        """Reserva a GPU para um job de fora: espera os pedidos em voo, descarrega o LLM (o motor guarda as
        conversas no disco, IK2_PARK_KEEP) e devolve quando nada esta carregado. Pedidos que chegam
        durante a reserva esperam na fila. Uma reserva por vez; LeaseBusy se nao der em wait_s."""
        max_s = float(max_s or self.pol["gpu_lease_max_s"])
        wait_s = float(self.pol["gpu_lease_wait_s"] if wait_s is None else wait_s)
        t0 = time.monotonic()
        deadline = t0 + wait_s
        while self.lease is not None:
            if time.monotonic() > deadline:
                raise LeaseBusy(f"GPU ja reservada por {self.lease['holder']}")
            await asyncio.sleep(0.5)
        try:
            await self.personaplex.stop_for_llm()
        except PersonaPlexError as e:
            raise LeaseBusy(f"a voz local nao parou: {e}") from e
        lease = {"id": uuid.uuid4().hex[:12], "holder": str(holder)[:64], "max_s": max_s, "since": t0,
                 "held": False, "held_at": None, "expires": None, "unloaded": None, "evt": asyncio.Event()}
        self.lease = lease
        self.emit("gpu_lease_wait", id=lease["id"], holder=lease["holder"], current=self.current,
                  inflight=sum(self.inflight.values()))
        self._wake.set()
        try:
            await asyncio.wait_for(lease["evt"].wait(), max(0.1, deadline - time.monotonic()))
        except BaseException as e:
            if self.lease is lease:   # (desistiu antes de pegar: a fila volta a andar)
                self._lease_end(reload=True, why="timeout" if isinstance(e, asyncio.TimeoutError) else "cancelled")
            if isinstance(e, asyncio.TimeoutError):
                raise LeaseBusy(f"o LLM nao saiu da GPU em {int(wait_s)}s "
                                f"({sum(self.inflight.values())} pedido(s) em voo)") from None
            raise
        return {"lease_id": lease["id"], "waited_s": round(time.monotonic() - t0, 1),
                "unloaded": lease["unloaded"], "expires_in_s": round(max_s)}

    def gpu_release(self, lease_id: str, reload: bool = True) -> dict | None:
        """Solta a reserva (None se o id nao e o da reserva atual). reload: recarrega o LLM que saiu por ela."""
        if self.lease is None or self.lease["id"] != lease_id:
            return None
        return self._lease_end(reload=reload, why="release")

    def _lease_end(self, reload: bool, why: str) -> dict:
        lease, self.lease = self.lease, None
        if lease["held"]:
            self.gpu_clock.release("job")
        mid = lease["unloaded"] if reload and lease["unloaded"] in self.models else None
        if mid:
            self.want_start = mid
        held_s = round(time.monotonic() - lease["held_at"], 1) if lease["held"] else 0.0
        self.emit("gpu_lease_end", id=lease["id"], holder=lease["holder"], why=why, held_s=held_s, reload=mid)
        self._wake.set()
        return {"released": True, "reload": mid, "held_s": held_s}

    async def _lease_tick(self, now: float, cur: str | None) -> float | None:
        """Passo do laco com uma reserva: tira o LLM quando ocioso, marca a reserva como pega, expira."""
        lease = self.lease
        if lease["held"]:
            left = lease["expires"] - now
            if left > 0:
                return left
            self.emit("gpu_lease_expired", id=lease["id"], holder=lease["holder"])
            self._lease_end(reload=True, why="expired")
            return None
        if cur is not None:
            if self.inflight[cur] > 0:
                return None   # (finish acorda o laco)
            lease["unloaded"] = cur
            await self._stop(reason=f"lease:{lease['holder']}")
        if self.state == "stopped" and self.current is None:
            t = time.monotonic()
            lease.update(held=True, held_at=t, expires=t + lease["max_s"])
            self.gpu_clock.hold("job")
            lease["evt"].set()
            self.emit("gpu_lease_held", id=lease["id"], holder=lease["holder"], unloaded=lease["unloaded"],
                      waited_s=round(t - lease["since"], 1))
            return lease["max_s"]
        return 0.5

    def lease_snapshot(self) -> dict | None:
        lease = self.lease
        if lease is None:
            return None
        now = time.monotonic()
        return {"id": lease["id"], "holder": lease["holder"], "held": lease["held"], "age_s": round(now - lease["since"], 1),
                "expires_in_s": round(lease["expires"] - now, 1) if lease["held"] else None,
                "unloaded": lease["unloaded"]}

    async def shutdown(self):
        if self._prewarm_stop is not None:
            self._prewarm_stop.set()
        for t in (self._mem_task, self._task):
            if t:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t
        for w in list(self.waiters):
            if not w.fut.done():
                w.fut.set_exception(BackendError("agendador encerrando"))
        if self.proc is not None:
            await self._stop(reason="shutdown", wait_gpu=False)
        self.lease = None
        self.gpu_clock.holders.clear()
        await self.gpu_clock.sync("shutdown")
        await self.client.aclose()

    async def _run(self):
        while True:
            self._wake.clear()
            try:
                timeout = await self._step()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # nao deixa o laco morrer
                self.emit("scheduler_error", error=repr(e))
                timeout = 2.0
            if timeout == 0:
                continue
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout)

    # ---------------------------------------------------------------- decisao
    def _pending(self) -> list[Waiter]:
        return [w for w in self.waiters if not w.fut.done()]

    def _pick(self, ws: list[Waiter]) -> Waiter | None:
        """Quem escolhe o proximo modelo: root primeiro (o mais antigo), senao o worker mais antigo."""
        if not ws:
            return None
        roots = [w for w in ws if self.models[w.model]["tier"] == "root"]
        return min(roots or ws, key=lambda w: w.t0)

    def _may_switch(self, cur: str, target: str, now: float) -> tuple[bool, float | None]:
        """Com o atual ocioso (inflight == 0) e alguem de outro modelo esperando: troca agora?
        Devolve (pode, segundos ate reavaliar)."""
        hold = now - self.ready_since
        idle = now - self.last_idle
        if self.models[cur]["tier"] == "root" or self.models[target]["tier"] == "root":
            # O `task` do omp bloqueia o orquestrador ate os subagentes voltarem: um pedido do root
            # significa que os workers acabaram, e um pedido de worker significa que o root esta
            # esperando. Em ambos os casos ceder na hora (respeitando o dwell minimo).
            need = self.pol["min_dwell_s"] - hold
            return (need <= 0, max(need, 0.05))
        # worker -> worker: o atual e sticky (cobre o tempo de rodar testes entre turnos).
        # Cede quando ficou ocioso por idle_grace_s OU ja esta no ar ha max_hold_s; reavalia no menor prazo.
        need = min(self.pol["idle_grace_s"] - idle, self.pol["max_hold_s"] - hold)
        return (need <= 0, max(need, 0.05))

    def _grant(self, cur: str):
        """Concede slots do modelo atual: pedidos de verdade antes dos auxiliares, FIFO dentro de cada grupo."""
        cap = self.models[cur]["max_inflight"]
        for w in sorted(self.waiters, key=lambda w: (w.aux, w.t0)):
            if self.inflight[cur] >= cap:
                break
            if w.model == cur and not w.fut.done():
                self.waiters.remove(w)
                w.granted = True
                if w.trace is not None:
                    w.trace.grant()
                self.inflight[cur] += 1
                w.fut.set_result(True)

    def _expire_aux(self, now: float) -> float | None:
        """Pedido auxiliar que esperou demais pelo root falha (o cliente nao fica pendurado para sempre)."""
        limit, soonest = self.pol["aux_timeout_s"], None
        for w in list(self.waiters):
            if not w.aux or w.fut.done():
                continue
            left = limit - (now - w.t0)
            if left <= 0:
                self.waiters.remove(w)
                w.fut.set_exception(BackendError(
                    f"{w.model}: pedido auxiliar esperou {limit}s sem o modelo ser carregado por um pedido de verdade"))
            else:
                soonest = left if soonest is None else min(soonest, left)
        return soonest

    async def _watch(self, proc: asyncio.subprocess.Process):
        await proc.wait()
        self._wake.set()

    # ---------------------------------------------------------------- pre-leitura
    def prefetch_list(self, mid: str) -> list[Path]:
        m = self.models[mid]
        if m["prefetch_paths"]:
            return [Path(os.path.expanduser(str(x))) for x in m["prefetch_paths"]]
        return model_files(render_cmd(mid, m))

    def predict_next(self, cur: str) -> str | None:
        """Proximo modelo provavel: worker no ar -> o root; root no ar -> o ultimo worker usado."""
        if self.models[cur]["tier"] == "worker":
            nxt = next((k for k, v in self.models.items() if v["tier"] == "root"), None)
        else:
            nxt = self._last_worker
        if nxt is None or nxt == cur or not (self.models[nxt]["prefetch"] and self.models[nxt]["prewarm"]):
            return None
        return nxt

    def _after_ready(self, mid: str):
        if self.models[mid]["tier"] == "worker":
            self._last_worker = mid
        if not (self.pf_cfg["enabled"] and self.pf_cfg["prewarm"]) or self.loaded_profile == "lowram":
            return
        if self.models[mid]["ram_guard"]:
            # modelo pesado em RAM (coder): sobra pouco e o page cache dele (experts.bin mapeado) nao deve ser expulso
            return
        nxt = self.predict_next(mid)
        if nxt is not None:
            asyncio.create_task(self._prewarm(mid, nxt))

    async def _prewarm(self, cur: str, nxt: str):
        await asyncio.sleep(self.pf_cfg["prewarm_delay_s"])
        if self.current != cur or self.state != "ready":
            return
        if self.models[cur]["prefetch"] and not self.models[cur]["prefetch_paths"]:
            # os GGUFs do modelo atual (llama) ja estao na VRAM: libera o cache para o proximo. Nunca para o
            # strata: ele le experts do arquivo mapeado durante o uso.
            await asyncio.to_thread(drop_cache, model_files(render_cmd(cur, self.models[cur])))
        avail, _ = self.read_memory()
        if avail is None:
            return
        budget = int(max(0.0, avail - self.pf_cfg["reserve_gib"]) * GIB)
        if budget < GIB:
            return
        stop = threading.Event()
        self._prewarm_stop = stop
        t0 = time.monotonic()
        n = await asyncio.to_thread(prefetch_files, self.prefetch_list(nxt),
                                    self.pf_cfg["prewarm_threads"], int(self.pf_cfg["chunk_mib"]) << 20,
                                    budget, stop)
        self.prewarm_info = {"model": nxt, "during": cur, "gib": round(n / GIB, 1),
                             "s": round(time.monotonic() - t0, 1), "at": time.strftime("%T"),
                             "interrupted": stop.is_set()}
        self.emit("prewarm", **self.prewarm_info)

    # ---------------------------------------------------------------- guarda de memoria
    def read_memory(self) -> tuple[float | None, float | None]:
        """(MemAvailable em GiB, PSI full avg10) ou (None, None) se nao der para ler."""
        try:
            avail = parse_meminfo(Path(self.mg_cfg["meminfo_path"]).read_text())["MemAvailable"] / GIB
        except (OSError, KeyError):
            return None, None
        psi = None
        with contextlib.suppress(OSError, KeyError):
            psi = parse_psi(Path(self.mg_cfg["psi_path"]).read_text())["full"]["avg10"]
        return avail, psi

    def ram_kill_msg(self, mid: str | None, within_s: float = 300) -> str | None:
        rk = self.ram_kill
        if mid and rk and rk["model"] == mid and time.monotonic() - rk["t"] < within_s:
            return rk["msg"]
        return None

    def _lowram_reason(self, avail: float | None) -> str | None:
        if time.monotonic() < self.low_ram_until:
            return "descarga recente por RAM"
        if avail is not None and avail < self.mg_cfg["lowram_below_gib"]:
            return f"RAM livre {avail:.1f} GiB no load"
        return None

    async def _mem_guard_loop(self):
        while True:
            try:
                await self._mem_tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # a guarda nunca derruba o agendador
                self.emit("memguard_error", error=repr(e))
            await asyncio.sleep(self.mg_cfg["interval_s"])

    async def _mem_tick(self):
        avail, psi = self.read_memory()
        if avail is None:
            return
        now = time.monotonic()
        level = self.memguard.observe(now, avail, psi)
        self.mem = {"available_gib": round(avail, 2), "psi_full_avg10": psi, "level": level}
        mid, proc = self.current, self.proc
        guarded = bool(mid and self.models[mid]["ram_guard"] and proc is not None
                       and proc.returncode is None and self.state in ("ready", "starting"))
        if guarded and self.state == "ready":
            # O earlyoom/kernel pode matar so o motor (strata-host) e deixar o `strata serve` vivo:
            # sem isto o agendador acharia que o modelo esta no ar.
            if self._engine is None or self._engine[0] != proc.pid:
                eng = _largest_child(proc.pid, int(self.mg_cfg["engine_min_gib"] * GIB))
                self._engine = (proc.pid, eng) if eng else None
            elif not _pid_alive(self._engine[1]):
                self.emit("engine_lost", model=mid, pid=self._engine[1])
                self._engine = None
                await self._ram_kill(mid, proc, avail, psi, why="o motor morreu (earlyoom/kernel por falta de RAM)")
                return
        # RAM baixa nunca descarrega o modelo (so avisa): a descarga perdia o cache das conversas.
        if level != "ok" and now - self._last_mem_warn >= self.mg_cfg["warn_every_s"]:
            self._last_mem_warn = now
            self.emit("mem_warn", available_gib=round(avail, 2), psi_full_avg10=psi, level=level, model=mid)

    async def _ram_kill(self, mid: str, proc: asyncio.subprocess.Process, avail: float, psi: float | None,
                        why: str | None = None):
        """Derruba o resto do backend depois que o motor morreu (engine_lost: earlyoom/kernel). Nao e
        chamado por RAM baixa. A limpeza normal (_stop, espera da VRAM) fica com o laco principal."""
        c = self.mg_cfg
        now = time.monotonic()
        msg = (f"{mid} caiu: {why or 'o motor morreu'} (RAM livre {avail:.1f} GiB). "
               f"O proximo pedido sobe o modelo de novo.")
        self.ram_kill = {"model": mid, "msg": msg, "t": now, "at": time.strftime("%F %T"),
                         "available_gib": round(avail, 2)}
        self.low_ram_until = now + c["lowram_hold_s"]
        self.memguard.reset()
        self.emit("ram_kill", model=mid, available_gib=round(avail, 2), psi_full_avg10=psi, state=self.state)
        self._timeline(mid, "ram_kill", msg)
        tree = _tree_pids(proc.pid)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), c["kill_timeout_s"])
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        for p in tree:
            with contextlib.suppress(psutil.Error):
                if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                    p.kill()
        self._wake.set()

    async def _step(self) -> float | None:
        if self.state == "ready" and self.proc is not None and self.proc.returncode is not None:
            by_ram = self.ram_kill_msg(self.current) is not None
            self.emit("backend_died", model=self.current, code=self.proc.returncode, by_ram=by_ram)
            await self._stop(reason="ram" if by_ram else "died")   # limpa sobras do grupo e espera a VRAM
        now = time.monotonic()
        aux_wake = self._expire_aux(now)

        def soon(*ts):
            ts = [t for t in (*ts, aux_wake) if t is not None]
            return min(ts) if ts else None

        cur = self.current if self.state == "ready" else None
        pending = self._pending()

        if self.lease is not None:
            # reserva da GPU: nada e concedido nem sobe; o atual sai quando ficar ocioso
            lease_wake = await self._lease_tick(now, cur)
            if self.lease is not None:
                return soon(lease_wake)
            cur = self.current if self.state == "ready" else None
            pending = self._pending()

        if cur is not None:
            others = [w for w in pending if w.model != cur]
            # `urgent`: quem pode tirar a vez do atual. Pedido auxiliar de root nao tira.
            urgent = [w for w in others if not w.aux]
            # Um root no ar atende a propria fila primeiro (e finita: ele so pede quando nao esta
            # bloqueado esperando subagentes). Um worker so para de receber pedidos novos (draining) se
            # um root (de verdade) espera, ou se outro worker espera e ele ja passou de max_hold_s.
            draining = self.models[cur]["tier"] == "worker" and (
                any(self.models[w.model]["tier"] == "root" for w in urgent)
                or (bool(urgent) and now - self.ready_since >= self.pol["max_hold_s"]))
            if not draining:
                self._grant(cur)
            pending = self._pending()

            if self.want_stop and not pending and self.inflight[cur] == 0:
                self.want_stop = False
                await self._stop(reason="admin")
                return None
            if self.inflight[cur] > 0:
                return soon()  # espera os pedidos em voo acabarem (finish acorda o laco)
            urgent = [w for w in pending if w.model != cur and not w.aux]
            if not urgent:
                return soon(self._idle_unload_deadline(now))
            target = self._pick(urgent)
            ok, wait = self._may_switch(cur, target.model, now)
            if not ok:
                return soon(wait)
            await self._stop(reason=f"switch->{target.model}")
            pending = self._pending()

        # nada carregado: sobe o modelo de quem esta esperando (pedidos de verdade antes dos auxiliares).
        # Quem motiva a subida e sempre concedido no passo seguinte (root nunca entra em draining).
        if not pending:
            if self.want_start in self.models:   # (fim de uma reserva: volta quem saiu por ela)
                mid, self.want_start = self.want_start, None
                await self._start(mid)
                return 0
            return soon()
        self.want_start = None
        target = self._pick([w for w in pending if not w.aux] or pending)
        await self._start(target.model)
        return 0

    def _idle_unload_deadline(self, now: float) -> float | None:
        cur = self.current
        ttl = self.models[cur]["idle_unload_s"] if cur else None
        if not ttl or self.inflight[cur] > 0:
            return None
        left = ttl - (now - self.last_idle)
        if left <= 0:
            self.want_stop = True
            return 0
        return left

    # ---------------------------------------------------------------- processos
    def _fail_waiters(self, mid: str, msg: str):
        for w in list(self.waiters):
            if w.model == mid and not w.fut.done():
                self.waiters.remove(w)
                w.fut.set_exception(BackendError(msg))

    async def _wait_gpu_free(self):
        g = self.cfg["gpu"]
        if not g["check"]:
            return
        deadline = time.monotonic() + g["free_timeout_s"]
        while True:
            res = await asyncio.to_thread(gpu_busy, g["ignore_re"])
            if res is None or res[0] <= g["busy_mib"]:
                return
            if time.monotonic() > deadline:
                raise BackendError(f"GPU ainda ocupada ({res[0]} MiB) apos {g['free_timeout_s']}s por: "
                                   f"{'; '.join(res[1])}")
            await asyncio.sleep(g["poll_s"])

    async def _start(self, mid: str):
        m = self.models[mid]
        t0 = time.monotonic()
        gpu_wait = 0.0
        from_model, stop_s = self._last_stop_model, self._last_stop_s
        self.state, self.current = "starting", mid
        self.emit("start", model=mid)
        self._timeline(mid, "starting", "start")
        pf_stop, pf_task = None, None
        if self._prewarm_stop is not None:
            self._prewarm_stop.set()   # o prewarm nao compete com o load de verdade
        if self.pf_cfg["enabled"] and m["prefetch"]:
            files = self.prefetch_list(mid)
            avail, _ = self.read_memory()
            budget = None if avail is None else int(max(0.0, avail - self.pf_cfg["reserve_gib"]) * GIB)
            pf_stop = threading.Event()
            pf_task = asyncio.create_task(asyncio.to_thread(
                prefetch_files, files, self.pf_cfg["threads"], int(self.pf_cfg["chunk_mib"]) << 20, budget, pf_stop))
        try:
            tw = time.monotonic()
            await self._wait_gpu_free()
            gpu_wait = time.monotonic() - tw
            cmd = render_cmd(mid, m)
            self.loaded_profile = "normal"
            if m["profile_lowram"]:
                avail, _ = self.read_memory()
                why = self._lowram_reason(avail)
                if why:
                    prof = Path(os.path.expanduser(str(m["profile_lowram"])))
                    alt = lowram_cmd(cmd, str(prof if prof.is_absolute() else self.config_dir / prof))
                    if alt is not None:
                        cmd, self.loaded_profile = alt, "lowram"
                        self.emit("profile", model=mid, profile="lowram", reason=why,
                                  available_gib=None if avail is None else round(avail, 2))
            env = {**os.environ, **{k: str(v) for k, v in m["env"].items()}}
            for k in m["env_unset"]:
                env.pop(k, None)
            log = open(self.state_dir / "logs" / f"{log_name(mid)}.log", "ab")
            log.write(f"\n===== {time.strftime('%F %T')} start {' '.join(cmd)}\n".encode())
            log.flush()
            self.proc = await asyncio.create_subprocess_exec(
                *wrap_oom(cmd, m["oom_score_adj"]), stdout=log, stderr=asyncio.subprocess.STDOUT,
                env=env, cwd=m["cwd"], start_new_session=True)
            log.close()
            asyncio.create_task(self._watch(self.proc))
            self.pidfile.write_text(json.dumps({
                "pid": self.proc.pid, "model": mid,
                "create_time": psutil.Process(self.proc.pid).create_time()}))
            await self._wait_ready(mid)
        except BaseException as e:
            if pf_stop is not None:
                pf_stop.set()
            msg = f"{mid}: falha ao subir ({e})" if isinstance(e, BackendError) else f"{mid}: {e!r}"
            self.emit("start_failed", model=mid, error=msg, after_s=round(time.monotonic() - t0, 1))
            if self.proc is not None:
                await self._stop(reason="start_failed", wait_gpu=False)
            self._record_swap(from_model=from_model, to_model=mid, reason="start",
                              stop_s=stop_s, gpu_wait_s=round(gpu_wait, 3),
                              start_s=round(time.monotonic() - t0, 3),
                              ok=False, error=msg)
            self._timeline(mid, "failed", msg)
            self.state, self.current = "stopped", None
            self._last_stop_model = self._last_stop_s = None
            self._fail_waiters(mid, msg)
            if isinstance(e, BackendError):
                return
            raise
        pf_gib = None
        if pf_task is not None:
            pf_stop.set()
            with contextlib.suppress(Exception):
                pf_gib = round(await pf_task / GIB, 1)
        self.state = "ready"
        self.ready_since = self.last_idle = time.monotonic()
        self.loaded_params[mid] = extract_model_params(
            m, config_dir=self.config_dir)["values"]
        took = round(self.ready_since - t0, 1)
        self.swaps.append({"to": mid, "ready_after_s": took, "at": time.strftime("%T")})
        self._record_swap(from_model=from_model, to_model=mid, reason="start",
                          stop_s=stop_s, gpu_wait_s=round(gpu_wait, 3),
                          start_s=took, ok=True)
        self._timeline(mid, "ready", "ready")
        self._last_stop_model = self._last_stop_s = None
        self.emit("ready", model=mid, start_s=took, profile=self.loaded_profile, prefetch_gib=pf_gib)
        self.gpu_clock.hold("llm")
        self._after_ready(mid)

    async def _wait_ready(self, mid: str):
        m = self.models[mid]
        deadline = time.monotonic() + m["ready_timeout_s"]
        url = self.upstream_url(mid, m["ready_path"])
        while True:
            if self.proc.returncode is not None:
                raise BackendError(self.ram_kill_msg(mid) or (
                    f"processo saiu com codigo {self.proc.returncode} "
                    f"(veja logs/{log_name(mid)}.log em {self.state_dir})"))
            if time.monotonic() > deadline:
                raise BackendError(f"nao ficou pronto em {m['ready_timeout_s']}s")
            with contextlib.suppress(httpx.HTTPError):
                r = await self.client.get(url, timeout=3)
                body_ok = not m["ready_contains"] or m["ready_contains"] in r.text
                if r.status_code == 200 and body_ok and (not m["ready_probe_chat"] or await self._probe_chat(mid)):
                    if m["ready_settle_s"]: await asyncio.sleep(m["ready_settle_s"])
                    return
            await asyncio.sleep(self.pol["ready_poll_s"])

    async def _probe_chat(self, mid: str) -> bool:
        m = self.models[mid]
        body = {"model": m["served_name"], "max_tokens": 1, "stream": False,
                "messages": [{"role": "user", "content": "ok"}]}
        try:
            r = await self.client.post(self.upstream_url(mid), json=body, timeout=300)
            return r.status_code == 200
        except httpx.HTTPError:
            return False

    async def _stop(self, reason: str, wait_gpu: bool = True):
        proc, mid = self.proc, self.current
        if proc is None:
            self.state, self.current = "stopped", None
            return
        t0 = time.monotonic()
        if proc.returncode is None:
            await self._kv_flush(mid, reason)
        self.state = "stopping"
        self.emit("stop", model=mid, reason=reason)
        self._timeline(mid, "stopping", reason)
        tree = _tree_pids(proc.pid)  # filhos que talvez tenham saido do grupo de processos
        stop_timeout = self.models[mid]["stop_timeout_s"] if mid else 60
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), stop_timeout)
        except asyncio.TimeoutError:
            self.emit("stop_timeout", model=mid, after_s=stop_timeout)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
        # sobras: qualquer descendente vivo (mesmo fora do grupo) e morto
        survivors = [p for p in tree if p.is_running() and p.status() != psutil.STATUS_ZOMBIE]
        for p in survivors:
            with contextlib.suppress(psutil.Error):
                p.terminate()
        _, alive = await asyncio.to_thread(psutil.wait_procs, survivors, 10)
        for p in alive:
            with contextlib.suppress(psutil.Error):
                p.kill()
        self.proc = None
        self.state, self.current = "stopped", None
        with contextlib.suppress(FileNotFoundError):
            self.pidfile.unlink()
        if wait_gpu:
            await self._wait_gpu_free()
        stop_s = round(time.monotonic() - t0, 1)
        self._last_stop_model, self._last_stop_s = mid, stop_s
        self._timeline(mid, "stopped", reason)
        self.emit("stopped", model=mid, stop_s=stop_s)
        self.gpu_clock.release("llm")

    async def _reap_orphans(self):
        """Mata o backend deixado por uma execucao anterior que morreu sem limpar."""
        try:
            rec = json.loads(self.pidfile.read_text())
            p = psutil.Process(rec["pid"])
            if abs(p.create_time() - rec["create_time"]) > 1:
                raise psutil.NoSuchProcess(rec["pid"])
        except (FileNotFoundError, ValueError, KeyError, psutil.Error):
            with contextlib.suppress(FileNotFoundError):
                self.pidfile.unlink()
            return
        self.emit("orphan_found", pid=rec["pid"], model=rec.get("model"))
        procs = _tree_pids(rec["pid"])
        for q in procs:
            with contextlib.suppress(psutil.Error):
                q.terminate()
        _, alive = await asyncio.to_thread(psutil.wait_procs, procs, 15)
        for q in alive:
            with contextlib.suppress(psutil.Error):
                q.kill()
        with contextlib.suppress(FileNotFoundError):
            self.pidfile.unlink()
        await self._wait_gpu_free()


# ------------------------------------------------------------------------ HTTP
def _err(status: int, msg: str, kind: str = "orquestrator_error", headers: dict | None = None):
    return JSONResponse({"error": {"message": msg, "type": kind}}, status_code=status, headers=headers)


def _sse_error(msg: str) -> bytes:
    return (f"data: {json.dumps({'error': {'message': msg, 'type': 'backend_unavailable'}})}\n\n"
            "data: [DONE]\n\n").encode()


def build_app(cfg: dict) -> FastAPI:
    sched: Scheduler
    store: Store

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal sched, store
        store = Store(Path(cfg["state_dir"]) / "orq.db")
        sched = Scheduler(cfg, store)
        app.state.sched = sched
        app.state.store = store
        await sched.start()
        sample_task = asyncio.create_task(sampler(store, cfg, sched), name="sampler")
        sched.emit("listening", **cfg["listen"], models=",".join(cfg["models"]))
        try:
            yield
        finally:
            sample_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sample_task
            await sched.shutdown()
            store.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    register_api(app, cfg)
    register_model_params_api(app, cfg)
    register_dashboard(app)
    register_chat_tools_api(app, cfg)
    register_assetgen_api(app, cfg)
    register_persistent_api(app, cfg)

    @app.get("/health")
    async def health():
        return {"status": "ok", "current": sched.current, "state": sched.state}

    async def _voice_backend(request: Request) -> str | None:
        name = request.query_params.get("backend")
        if not name:
            try:
                body = await request.json()
            except Exception:
                body = None
            if isinstance(body, dict):
                name = body.get("backend")
        name = str(name).strip() if name else ""
        return name or None

    @app.get("/status")
    async def status():
        st = sched.status()
        st["personaplex"] = await sched.personaplex.status()
        plex = st["personaplex"]
        info = plex.get("backend_info") or {}
        st["voice"] = {
            "mode": "personaplex" if plex["running"] else "text",   # compatibilidade
            "active": plex["running"],
            "url": plex["url"],
            "swap": "exclusive",
            "backend": plex.get("backend"),
            "default_backend": plex.get("default_backend"),
            "backend_mode": info.get("mode"),
            "protocol": info.get("protocol"),
            "language": info.get("language"),
            "tools": info.get("tools"),
            "turn_based": info.get("mode") == "turn-based",
            "backends": {
                name: {"running": item.get("running"), "health": item.get("health"),
                       "mode": item.get("mode"), "enabled": item.get("enabled"),
                       "pid": item.get("pid")}
                for name, item in (plex.get("backends") or {}).items()
            },
        }
        return st

    @app.get("/v1/models")
    async def list_models():
        return {"object": "list", "data": [
            {"id": mid, "object": "model", "created": 0, "owned_by": "orquestrator"} for mid in sched.models]}

    @app.post("/admin/load/{mid}")
    async def admin_load(mid: str, request: Request):
        if not local_post_ok(request):
            return _err(403, "origem nao permitida", "forbidden")
        mid = sched.resolve(mid)
        if mid is None:
            return _err(404, "modelo desconhecido")
        try:
            await sched.personaplex.stop_for_llm()
        except PersonaPlexError as e:
            return _err(503, f"voz local nao parou: {e}", "personaplex_busy")
        try:
            w = sched.enqueue(mid)
        except QueueFull:
            return _err(503, "fila cheia", headers={"Retry-After": "5"})
        try:
            await w.fut
        except BackendError as e:
            return _err(503, str(e))
        finally:
            sched.finish(w)
        return {"loaded": mid}

    @app.post("/admin/personaplex/start")
    @app.post("/admin/voice/start")
    async def admin_personaplex_start(request: Request):
        if not local_post_ok(request):
            return _err(403, "origem nao permitida", "forbidden")
        backend = await _voice_backend(request)
        try:
            return await sched.personaplex.start(backend)
        except PersonaPlexUnknownBackend as e:
            return _err(400, str(e), "unknown_backend")
        except PersonaPlexUnavailable as e:
            return _err(503, str(e), "backend_unavailable")
        except PersonaPlexBusy as e:
            return _err(409, str(e), "personaplex_busy")
        except PersonaPlexError as e:
            return _err(503, str(e), "personaplex_error")

    @app.post("/admin/personaplex/stop")
    @app.post("/admin/voice/stop")
    async def admin_personaplex_stop(request: Request):
        if not local_post_ok(request):
            return _err(403, "origem nao permitida", "forbidden")
        try:
            return await sched.personaplex.stop()
        except PersonaPlexError as e:
            return _err(503, str(e), "personaplex_error")

    @app.get("/admin/personaplex/status")
    @app.get("/admin/voice/status")
    async def admin_personaplex_status():
        return await sched.personaplex.status()

    @app.post("/admin/gpu/lease")
    async def admin_gpu_lease(request: Request):
        """Reserva a GPU para um job: {holder, max_s, wait_s} -> {lease_id, waited_s, unloaded}."""
        if not local_post_ok(request):
            return _err(403, "origem nao permitida", "forbidden")
        try:
            body = await request.json()
        except Exception:
            body = None
        body = body if isinstance(body, dict) else {}
        try:
            return await sched.gpu_lease(str(body.get("holder") or "job"), body.get("max_s"), body.get("wait_s"))
        except LeaseBusy as e:
            return _err(409, str(e), "gpu_busy")

    @app.post("/admin/gpu/release")
    async def admin_gpu_release(request: Request):
        """Solta a reserva: {lease_id, reload: true} -> {released, reload}."""
        if not local_post_ok(request):
            return _err(403, "origem nao permitida", "forbidden")
        try:
            body = await request.json()
        except Exception:
            body = None
        body = body if isinstance(body, dict) else {}
        r = sched.gpu_release(str(body.get("lease_id") or ""), bool(body.get("reload", True)))
        if r is None:
            return _err(404, "reserva desconhecida ou ja encerrada", "no_lease")
        return r

    @app.post("/sessions/end")
    async def sessions_end(request: Request):
        """Uma conversa que acabou (o subagente entregou o relatorio): {session} -> {ended}. O engine no ar deixa de
        guardar copia dela na RAM e no SSD. Sem modelo no ar, ou com um engine que nao conhece a rota, ended = false."""
        if not local_post_ok(request):
            return _err(403, "origem nao permitida", "forbidden")
        try:
            body = await request.json()
        except Exception:
            body = None
        sess = body.get("session") if isinstance(body, dict) else None
        if not isinstance(sess, str) or not sess.strip() or len(sess) > 200:
            return _err(400, "session: o id que a conversa mandou em x-opencode-session-id")
        return {"ended": await sched.end_session(sess.strip())}

    @app.post("/admin/stop")
    async def admin_stop(request: Request):
        if not local_post_ok(request):
            return _err(403, "origem nao permitida", "forbidden")
        sched.want_stop = True
        sched._wake.set()
        return {"stopping": True, "note": "para quando nao houver pedidos em voo nem na fila"}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        try:
            body = await request.json()
        except Exception:
            return _err(400, "JSON invalido")
        mid = sched.resolve(body.get("model"))
        if mid is None:
            return _err(404, f"modelo {body.get('model')!r} desconhecido; disponiveis: {list(sched.models)}")
        requested_model = body.get("model")
        # Duplicata do opencode: decide antes de qualquer espera, para guardar a ordem de chegada do par.
        sess_id = request.headers.get(SESSION_HEADERS[0])
        cport = request.client.port if request.client else None
        if sched.models[mid].get("dup_guard") and body.get("tools") and sess_id:
            first = sched.dup_guard.check(sess_id, len(body.get("messages") or []), time.monotonic(), cport)
            if first:
                first_o, dup_o = await asyncio.gather(asyncio.to_thread(origin, first["first_port"]),
                                                      asyncio.to_thread(origin, cport))
                sched.emit("dup_dropped", model=mid,
                           sess=hashlib.blake2s(sess_id.encode(), digest_size=4).hexdigest(),
                           sub=SESSION_HEADERS[1] in request.headers, msgs=len(body.get("messages") or []),
                           first_msgs=first["first_msgs"], gap_ms=first["gap_ms"], n=sched.dup_guard.dropped,
                           first_port=first["first_port"], port=cport,
                           first_pid=first_o.get("pid"), first_proc=first_o.get("proc"), first_cwd=first_o.get("cwd"),
                           pid=dup_o.get("pid"), proc=dup_o.get("proc"), cwd=dup_o.get("cwd"))
                headers = {"X-Orq-Dup-Dropped": "1"}
                if body.get("stream"):
                    usage = bool((body.get("stream_options") or {}).get("include_usage"))
                    return StreamingResponse((c.encode() for c in empty_sse(requested_model or mid, usage)),
                                             media_type="text/event-stream", headers=headers)
                return JSONResponse(empty_completion(requested_model or mid), headers=headers)
        miro_tools = bool(body.get("tools")) and sched.models[mid].get("tool_call_format") == "miro"
        client_stream = bool(body.get("stream"))
        if miro_tools:
            # O Miro pode devolver XML cru; forca JSON para normalizar e, se o
            # cliente pediu stream, sintetiza o SSE depois.
            body["stream"] = False
        body = force_system_prompt(body, sched.models[mid].get("system_prompt"),
                                   sched.models[mid].get("system_prompt_keep"))
        body = inject_tool_prompt(body, sched.models[mid].get("tool_prompt", ""))
        if mid == sched.local_planner_model() and not sched.local_planner_enabled():
            return _err(503, "consultor local (planner) desligado; ligue com "
                             "`bin/orq planners enable local` ou no dashboard",
                        "consultant_disabled")
        try:
            if await sched.personaplex.stop_for_llm():
                sched.emit("personaplex_preempted_by_text", model=mid)
        except PersonaPlexError as e:
            return _err(503, f"voz local nao parou para carregar {mid}: {e}",
                        "personaplex_busy")
        aux = sched.is_aux(mid, body)
        fwd = {h: request.headers[h] for h in SESSION_HEADERS if request.headers.get(h)}
        trace = RequestTrace(model=mid, aux=aux, stream=client_stream)
        try:
            w = sched.enqueue(mid, aux, trace)
        except QueueFull:
            return _err(503, "fila cheia", headers={"Retry-After": "5"})
        if cfg.get("debug", {}).get("log_requests", True):   # so metadados, nunca o conteudo
            sched.emit("request", model=mid, aux=aux, stream=client_stream,
                       msgs=len(body.get("messages") or []), tools=len(body.get("tools") or []),
                       max_tokens=body.get("max_tokens") or body.get("max_completion_tokens"),
                       ctk=json.dumps(body.get("chat_template_kwargs"), separators=(",", ":")),
                       effort=body.get("reasoning_effort"), keys="|".join(sorted(body)),
                       # (sessao do opencode: 8 hex de um hash do id, so para medir; sub = pedido de subagente)
                       sess=hashlib.blake2s(fwd[SESSION_HEADERS[0]].encode(), digest_size=4).hexdigest()
                       if SESSION_HEADERS[0] in fwd else None, sub=SESSION_HEADERS[1] in fwd, cport=cport)
        # Depois do log acima: o evento `request` continua mostrando o que o cliente pediu.
        body = force_sampling(body, sched.models[mid].get("sampling"))
        body = force_unlimited_thinking(body, bool(sched.models[mid].get("unlimited_thinking")))
        body = force_drop_tools(body, bool(sched.models[mid].get("drop_tools")))
        body = {**body, "model": sched.models[mid]["served_name"]}
        url = sched.upstream_url(mid)
        keepalive = sched.pol["sse_keepalive_s"]

        # Tool call vazada como texto (Qwen coder IQ1_M): resgata ou refaz o pedido (orq/leakguard.py).
        # So com `tools` na requisicao; texto normal e raciocinio continuam em stream ao vivo.
        leak_n = int(sched.models[mid].get("leak_retries") or 0)
        guard_leaks = leak_n > 0 and bool(body.get("tools"))
        leak_fmt = LEAK_FORMATS[sched.models[mid].get("leak_format") or "qwen"]

        def leak_emit(action: str, **kw):
            sched.emit("leak_guard", model=mid, action=action, **kw)

        def sse_source(resp):
            if guard_leaks and resp.status_code == 200:
                return guarded_sse(resp, client=sched.client, url=url, body=body, retries=leak_n, emit=leak_emit,
                                   **leak_fmt)
            return resp.aiter_raw()

        if not body.get("stream"):
            try:
                await w.fut
                await sched.kv_before(mid, body)
                r = await sched.client.post(url, json=body, headers=fwd)
                trace.http_status = r.status_code
                payload = None
                if r.status_code == 200:
                    with contextlib.suppress(Exception):
                        payload = r.json()
                        trace.usage, trace.timings = parse_usage_timings(payload)
                else:
                    trace.finish(status="error", error=f"HTTP {r.status_code}")
                if miro_tools and isinstance(payload, dict):
                    miro_norm = lambda p: normalize_miro_payload(p, body.get("tools") or [], requested_model or mid)  # noqa: E731
                    payload = miro_norm(payload)
                    if leak_n > 0:
                        # Bloco de tool que o parser nao converteu (tool inexistente, ex. `models`): sem isto o
                        # cliente recebe o XML como texto final com finish=stop e o agente para. Refaz com a
                        # lista de tools reais (orq/leakguard.py).
                        payload = await guard_json(
                            sched.client, url, body, payload, leak_n, leak_emit, markers=MIRO_MARKERS,
                            rescuer=lambda text, tools: parse_miro_tool_content(text, tools)[1],
                            nudger=miro_nudge, normalize=miro_norm)
                    trace.finish()
                    sched.record_request(trace)
                    if client_stream:
                        return miro_sse_stream(payload, requested_model or mid)
                    return Response(
                        json.dumps(payload, ensure_ascii=False),
                        status_code=200,
                        media_type="application/json",
                    )
                if guard_leaks and isinstance(payload, dict):
                    payload = await guard_json(sched.client, url, body, payload, leak_n, leak_emit, **leak_fmt)
                    trace.finish()
                    sched.record_request(trace)
                    return Response(json.dumps(payload, ensure_ascii=False), status_code=200,
                                    media_type="application/json")
                trace.finish()
                sched.record_request(trace)
                return Response(r.content, status_code=r.status_code,
                                media_type=r.headers.get("content-type", "application/json"))
            except BackendError as e:
                trace.finish(status="error", error=str(e))
                sched.record_request(trace)
                return _err(503, str(e), "backend_unavailable")
            except httpx.HTTPError as e:
                if ram_msg := sched.ram_kill_msg(mid):
                    trace.finish(status="error", error=ram_msg)
                    sched.record_request(trace)
                    return _err(503, ram_msg, "memory_guard")
                trace.finish(status="error", error=f"backend {mid}: {e!r}")
                sched.record_request(trace)
                return _err(502, f"backend {mid}: {e!r}", "bad_gateway")
            except asyncio.CancelledError:
                trace.finish(status="client_gone")
                sched.record_request(trace)
                raise
            finally:
                sched.finish(w)

        # streaming: se o modelo ja esta no ar o status do upstream e repassado como esta; se vai
        # haver troca, responde 200 na hora e manda comentarios SSE ate o modelo ficar pronto
        # (evita o timeout de primeiro byte do cliente durante carga de minutos).
        try:
            done, _ = await asyncio.wait({w.fut}, timeout=0.25)
            if done:
                w.fut.result()
                await sched.kv_before(mid, body)
                r = await sched.client.send(sched.client.build_request("POST", url, json=body, headers=fwd), stream=True)
                trace.http_status = r.status_code

                async def relay():
                    parser = SSEUsageParser()
                    try:
                        async for chunk in sse_source(r):
                            parser.feed(chunk)
                            if parser.first_token_seen:
                                trace.first_token()
                            yield chunk
                        if r.status_code != 200:
                            trace.finish(status="error", error=f"HTTP {r.status_code}")
                    except (asyncio.CancelledError, GeneratorExit):
                        trace.finish(status="client_gone")
                        raise
                    except Exception as e:
                        if ram_msg := sched.ram_kill_msg(mid):
                            trace.finish(status="error", error=ram_msg)
                            yield _sse_error(ram_msg)
                            return
                        trace.finish(status="error", error=repr(e))
                        raise
                    finally:
                        trace.usage, trace.timings = parser.usage, parser.timings
                        trace.completion_chars = parser.completion_chars
                        trace.finish()
                        sched.record_request(trace)
                        with contextlib.suppress(Exception):
                            await r.aclose()
                        sched.finish(w)

                return StreamingResponse(
                    relay(), status_code=r.status_code, background=BackgroundTask(sched.finish, w),
                    media_type=r.headers.get("content-type", "text/event-stream"),
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        except BackendError as e:
            trace.finish(status="error", error=str(e))
            sched.record_request(trace)
            sched.finish(w)
            return _err(503, str(e), "backend_unavailable")
        except httpx.HTTPError as e:
            trace.finish(status="error", error=f"backend {mid}: {e!r}")
            sched.record_request(trace)
            sched.finish(w)
            return _err(502, f"backend {mid}: {e!r}", "bad_gateway")
        except asyncio.CancelledError:
            trace.finish(status="client_gone")
            sched.record_request(trace)
            sched.finish(w)
            raise
        except BaseException:
            trace.finish(status="error", error="falha interna")
            sched.record_request(trace)
            sched.finish(w)
            raise

        async def waiting():
            t0 = time.monotonic()
            parser = SSEUsageParser()
            r = None
            try:
                while True:
                    done, _ = await asyncio.wait({w.fut}, timeout=keepalive)
                    if done:
                        break
                    yield f": aguardando {mid} ({int(time.monotonic() - t0)}s)\n\n".encode()
                w.fut.result()
                await sched.kv_before(mid, body)
                r = await sched.client.send(sched.client.build_request("POST", url, json=body, headers=fwd), stream=True)
                trace.http_status = r.status_code
                if r.status_code != 200:
                    msg = f"{mid}: HTTP {r.status_code}: {(await r.aread())[:500]!r}"
                    trace.finish(status="error", error=msg)
                    yield _sse_error(msg)
                    return
                async for chunk in sse_source(r):
                    parser.feed(chunk)
                    if parser.first_token_seen:
                        trace.first_token()
                    yield chunk
            except (BackendError, asyncio.CancelledError) as e:
                if isinstance(e, BackendError):
                    trace.finish(status="error", error=str(e))
                    yield _sse_error(str(e))
                else:
                    trace.finish(status="client_gone")
                    raise
            except httpx.HTTPError as e:
                msg = sched.ram_kill_msg(mid) or f"backend {mid}: {e!r}"
                trace.finish(status="error", error=msg)
                yield _sse_error(msg)
            except Exception as e:
                trace.finish(status="error", error=repr(e))
                raise
            finally:
                trace.usage, trace.timings = parser.usage, parser.timings
                trace.completion_chars = parser.completion_chars
                trace.finish()
                sched.record_request(trace)
                if r is not None:
                    with contextlib.suppress(Exception):
                        await r.aclose()
                sched.finish(w)

        return StreamingResponse(waiting(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(Path(__file__).with_name("config.yaml")))
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    ap.add_argument("--check", action="store_true", help="valida a config e mostra os comandos, sem subir")
    a = ap.parse_args()
    cfg = load_config(a.config)
    if a.host:
        cfg["listen"]["host"] = a.host
    if a.port:
        cfg["listen"]["port"] = a.port
    if a.check:
        print(f"listen : {cfg['listen']['host']}:{cfg['listen']['port']}   state: {cfg['state_dir']}")
        print(f"policy : {cfg['policy']}")
        for mid, m in cfg["models"].items():
            print(f"\n[{mid}] tier={m['tier']} max_inflight={m['max_inflight']} port={m['port']} "
                  f"served={m['served_name']} ready={m['ready_path']} ({m['ready_timeout_s']}s)")
            print("  " + " ".join(render_cmd(mid, m)))
        return
    uvicorn.run(build_app(cfg), host=cfg["listen"]["host"], port=cfg["listen"]["port"],
                log_level="warning", timeout_graceful_shutdown=30)


if __name__ == "__main__":
    sys.exit(main())
