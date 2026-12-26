"""Parametros de runtime editaveis dos modelos: `-ts`, `-ctk`, `-ctv` e `-c`.

O dashboard usa este modulo para ler, validar e gravar **apenas** esses quatro
flags no `config.yaml`, sem tocar no resto do arquivo (comentarios, outros flags,
policy, consultores...). A gravacao e textual e atomica; depois de gravar o YAML
e reparseado e comparado com o original para garantir que nada mais mudou.

Excecao: o `coder` roda `strata serve` e o contexto efetivo dele **nao** e o
`-c` do `config.yaml`; e o `--max-context` dentro do profile JSON apontado por
`--profile` (`profiles/coder.json`). Para ele, `ctx` e lido/gravado nesse
profile (troca textual so do token do valor; layout/ordem preservados; fallback
JSON indentado se o formato for exotico; backup
`profiles/coder.json.bak-modelparams-*`). O `strata serve 0.2.6` nao
aceita `c N` como argumento; se sobrar um `c N` no cmd, a UI avisa que o
proximo load tende a falhar e que o contexto real continua sendo o profile.

Sem dependencia de GPU/FastAPI: os testes rodam so com YAML/JSON e arquivos
temporarios.

Baseline: um JSON imutavel (por convencao em `data/model_params_baseline.json`)
com os valores de hoje. O reset restaura somente esses flags; nunca o resto do
`config.yaml` e nunca outros campos do profile.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

PARAM_FLAGS = {"split": "-ts", "ctk": "-ctk", "ctv": "-ctv", "ctx": "-c"}
PARAM_FIELDS = tuple(PARAM_FLAGS)
KV_QUANTS = ("q4_0", "q5_0", "q8_0", "f16")
CTX_MIN = 1024
CTX_MAX = 1_048_576
# Strata: `--max-context` no profile do engine. 262144 e o context_tokens
# nativo do coder (strata models inspect coder-iq1_m); o baseline em uso e
# 131072. Nao ha um maximo documentado no `strata serve --help`, entao o teto
# duro validado aqui e o contexto nativo do modelo.
PROFILE_CTX_FLAG = "--max-context"
PROFILE_CTX_MIN = 1024
PROFILE_CTX_MAX = 262_144
PROFILE_CTX_RECOMMENDED = 131_072
SPLIT_MAX_PARTS = 8
READONLY_FLAGS = {"ngl": "-ngl", "fa": "-fa", "np": "-np", "ub": "-ub"}
BASELINE_VERSION = 1
BASELINE_NAME = "model_params_baseline.json"


class ParamError(ValueError):
    """Erro de validacao/leitura que vira HTTP 400 no dashboard."""


# ---------------------------------------------------------------------------
# leitura do cmd
# ---------------------------------------------------------------------------
def _flag_index(cmd: list, flag: str) -> int | None:
    for i, item in enumerate(cmd):
        if str(item) == flag:
            return i
    return None


def _find_value(cmd: list, flag: str) -> tuple[int, Any] | None:
    idx = _flag_index(cmd, flag)
    if idx is None or idx + 1 >= len(cmd):
        return None
    return idx, cmd[idx + 1]


def _find_arg(args: list, flag: str) -> tuple[int, Any] | None:
    """Como `_find_value`, mas aceita tambem `--flag=valor`."""
    for i, item in enumerate(args):
        text = str(item)
        if text == flag:
            if i + 1 < len(args):
                return i, args[i + 1]
            return None
        if text.startswith(flag + "="):
            return i, text.split("=", 1)[1]
    return None


def _ctx_value(raw: Any):
    """Devolve int quando o valor atual e um inteiro simples; senao o texto cru."""
    if raw is None:
        return None
    text = str(raw).strip()
    if re.fullmatch(r"\d+", text):
        return int(text)
    return text


def _config_dir(config_dir: str | Path | None) -> Path | None:
    return Path(config_dir).expanduser() if config_dir else None


def _display_path(path: Path, config_dir: Path | None) -> str:
    if config_dir:
        try:
            return str(path.resolve().relative_to(config_dir.resolve()))
        except (OSError, ValueError):
            pass
    return str(path)


def profile_path_for_model(model: dict, config_dir: str | Path | None = None) -> Path | None:
    """Profile JSON apontado por `--profile`/`--config` no cmd (Strata)."""
    cmd = [str(a) for a in (model.get("cmd") or [])]
    found = _find_arg(cmd, "--profile") or _find_arg(cmd, "--config")
    if not found:
        return None
    raw = str(found[1]).strip()
    if not raw:
        return None
    path = Path(os.path.expanduser(raw))
    base = _config_dir(config_dir)
    if not path.is_absolute():
        path = (base or Path.cwd()) / path
    return path


def ctx_source_for_model(model: dict, mid: str = "",
                         config_dir: str | Path | None = None) -> dict:
    """De onde vem o contexto efetivo: `-c` do cmd ou profile do Strata.

    Devolve um dict serializavel para a UI/API. `kind` e `cmd`, `profile` ou
    `none`. Para profile, inclui caminho, flag, valor e erros de leitura.
    """
    base = _config_dir(config_dir)
    cmd = [str(a) for a in (model.get("cmd") or [])]
    profile = profile_path_for_model(model, base)
    if profile is not None:
        source = {
            "kind": "profile",
            "path": str(profile),
            "display_path": _display_path(profile, base),
            "flag": PROFILE_CTX_FLAG,
            "exists": profile.exists(),
            "value": None,
            "model_name": None,
            "error": None,
        }
        try:
            data = json.loads(profile.read_text(encoding="utf-8"))
        except OSError as e:
            source["error"] = f"nao consegui ler o profile: {e}"
            return source
        except ValueError as e:
            source["error"] = f"profile JSON invalido: {e}"
            return source
        if not isinstance(data, dict):
            source["error"] = "profile JSON nao e um objeto"
            return source
        source["model_name"] = data.get("model_name")
        args = data.get("args")
        found = _find_arg(args, PROFILE_CTX_FLAG) if isinstance(args, list) else None
        if found is None:
            source["error"] = f"profile sem {PROFILE_CTX_FLAG}"
            return source
        raw = found[1]
        source["raw"] = str(raw)
        if isinstance(raw, bool) or not re.fullmatch(r"\d+", str(raw).strip()):
            source["error"] = f"{PROFILE_CTX_FLAG} nao e inteiro no profile: {raw!r}"
            return source
        source["value"] = int(str(raw).strip())
        source["arg_index"] = found[0]
        return source
    found = _find_value(cmd, "-c")
    if found is not None:
        return {"kind": "cmd", "flag": "-c", "value": _ctx_value(found[1])}
    return {"kind": "none"}


def _cmd_ctx_warnings(model: dict) -> list[str]:
    """Avisos de argumentos que o engine nao aceita (ex.: `c N` no Strata)."""
    cmd = [str(a) for a in (model.get("cmd") or [])]
    warnings: list[str] = []
    exe = Path(cmd[0]).name.lower() if cmd else ""
    if "strata" not in exe:
        return warnings
    for i in range(len(cmd) - 1):
        if cmd[i] == "c" and re.fullmatch(r"\d+", cmd[i + 1]):
            warnings.append(
                f"o cmd tem `c {cmd[i + 1]}`, que o `strata serve` nao aceita "
                "(unrecognized arguments); o proximo load tende a falhar. "
                f"O contexto real vem de {PROFILE_CTX_FLAG} no profile; remova "
                "`c N` do cmd num momento seguro.")
    return warnings


def extract_model_params(model: dict, config_dir: str | Path | None = None) -> dict:
    """Valores atuais e suporte de cada flag no `cmd`/profile do modelo.

    `values.ctx` e int quando o YAML/profile traz um inteiro; os demais sao
    texto. No `coder`/Strata, `ctx` vem de `--max-context` no profile apontado
    por `--profile`; os outros flags continuam vindo do `cmd` (e aparecem como
    "nao usa" quando ausentes).
    """
    base = _config_dir(config_dir)
    cmd = list(model.get("cmd") or [])
    values: dict = {}
    supports: dict = {}
    for key, flag in PARAM_FLAGS.items():
        if key == "ctx":
            continue
        found = _find_value(cmd, flag)
        supports[key] = found is not None
        values[key] = None if found is None else str(found[1])
    source = ctx_source_for_model(model, config_dir=base)
    supports["ctx"] = source["kind"] in ("cmd", "profile") and source.get("value") is not None
    ctx_limits = {"ctx_min": CTX_MIN, "ctx_max": CTX_MAX}
    if source["kind"] == "profile":
        ctx_limits = {"ctx_min": PROFILE_CTX_MIN, "ctx_max": PROFILE_CTX_MAX}
    values["ctx"] = source.get("value") if supports["ctx"] else None
    # O scheduler guarda o valor pedido em memoria; o profile em disco ja foi
    # gravado pelo Apply (o backend no ar continua com o valor antigo).
    override = (model.get("param_overrides") or {}).get("ctx")
    if supports["ctx"] and source["kind"] == "profile" and override is not None:
        with contextlib.suppress(TypeError, ValueError):
            values["ctx"] = int(override)
    readonly: dict = {}
    for key, flag in READONLY_FLAGS.items():
        found = _find_value(cmd, flag)
        if found is not None:
            readonly[key] = str(found[1])
    warnings = list(_cmd_ctx_warnings(model))
    if source.get("error"):
        warnings.append(f"{source.get('display_path') or source.get('path')}: {source['error']}")
    return {
        "values": values,
        "supports": supports,
        "readonly": readonly,
        "ctx_source": source,
        "ctx_limits": ctx_limits,
        "warnings": warnings,
    }


def _engine_name(model: dict) -> str:
    cmd = [str(a) for a in (model.get("cmd") or [])]
    if not cmd:
        return ""
    exe = Path(cmd[0]).name
    if len(cmd) > 1 and cmd[1] in ("serve", "server", "run"):
        return f"{exe} {cmd[1]}"
    return exe


def model_params_view(mid: str, model: dict,
                      config_dir: str | Path | None = None) -> dict:
    data = extract_model_params(model, config_dir=config_dir)
    limits = dict(data["ctx_limits"])
    if data["ctx_source"].get("kind") == "profile":
        limits["ctx_recommended"] = PROFILE_CTX_RECOMMENDED
    return {
        "id": mid,
        "tier": model.get("tier"),
        "port": model.get("port"),
        "served_name": model.get("served_name"),
        "engine": _engine_name(model),
        "values": data["values"],
        "supports": data["supports"],
        "readonly": data["readonly"],
        "ctx_source": data["ctx_source"],
        "limits": limits,
        "warnings": data["warnings"],
    }


# ---------------------------------------------------------------------------
# validacao
# ---------------------------------------------------------------------------
def _fmt_number(n: float) -> str:
    text = f"{n:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def validate_split(value: Any) -> str:
    """Valida `-ts`: numeros >= 0 separados por virgula, soma > 0."""
    if not isinstance(value, str):
        raise ParamError('split (-ts) deve ser texto, ex. "9.5,12.5"')
    raw = value.strip()
    if not raw:
        raise ParamError('split (-ts) vazio; use numeros separados por virgula, ex. "9.5,12.5"')
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) > SPLIT_MAX_PARTS:
        raise ParamError(f"split (-ts) tem {len(parts)} partes; maximo {SPLIT_MAX_PARTS}")
    nums: list[float] = []
    for part in parts:
        if not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)", part):
            raise ParamError(
                f'split (-ts) invalido em {value!r}: use numeros nao negativos '
                'separados por virgula, ex. "9.5,12.5"')
        n = float(part)
        if not math.isfinite(n):
            raise ParamError(f"split (-ts) invalido em {value!r}: numero nao finito")
        if n < 0:
            raise ParamError(f"split (-ts) invalido em {value!r}: valores devem ser >= 0")
        nums.append(n)
    if sum(nums) <= 0:
        raise ParamError(f"split (-ts) invalido em {value!r}: a soma deve ser > 0")
    return ",".join(_fmt_number(n) for n in nums)


def _validate_ctx(value: Any, *, max_value: int = CTX_MAX,
                  label: str = "contexto (-c)") -> int:
    if isinstance(value, bool):
        raise ParamError(f"{label} deve ser inteiro")
    if isinstance(value, int):
        n = value
    elif isinstance(value, float) and value.is_integer():
        n = int(value)
    elif isinstance(value, str) and re.fullmatch(r"\d+", value.strip()):
        n = int(value.strip())
    else:
        raise ParamError(f"{label} deve ser inteiro (recebido {value!r})")
    lo = CTX_MIN if max_value == CTX_MAX else PROFILE_CTX_MIN
    if n < lo or n > max_value:
        raise ParamError(f"{label} fora da faixa: {n}; use entre {lo} e {max_value}")
    return n


def _validate_kv(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ParamError(f"{field} deve ser texto; use {', '.join(KV_QUANTS)}")
    value = value.strip().lower()
    if value not in KV_QUANTS:
        raise ParamError(f"{field} invalido: {value!r}; use {', '.join(KV_QUANTS)}")
    return value


def validate_updates(updates: Any, models: dict,
                     config_dir: str | Path | None = None) -> dict[str, dict]:
    """Valida e normaliza `{modelo: {campo: valor}}` contra cmd/profile.

    Levanta `ParamError` com mensagem pronta para o dashboard.
    """
    if not isinstance(updates, dict) or not updates:
        raise ParamError("nenhuma alteracao informada")
    if len(updates) > 64:
        raise ParamError("modelos demais na requisicao")
    normalized: dict[str, dict] = {}
    for mid, fields in updates.items():
        if not isinstance(mid, str) or mid not in models:
            raise ParamError(f"modelo desconhecido: {mid!r}")
        if not isinstance(fields, dict) or not fields:
            raise ParamError(f"{mid}: informe ao menos um campo ({', '.join(PARAM_FIELDS)})")
        unknown = sorted(set(fields) - set(PARAM_FIELDS))
        if unknown:
            raise ParamError(f"{mid}: campo(s) desconhecido(s): {', '.join(unknown)}; "
                             f"use {', '.join(PARAM_FIELDS)}")
        data = extract_model_params(models[mid], config_dir=config_dir)
        supports = data["supports"]
        values: dict = {}
        for key, value in fields.items():
            if not supports.get(key):
                raise ParamError(f"{mid}: o modelo nao usa {PARAM_FLAGS[key]} neste config.yaml")
            if key == "split":
                values[key] = validate_split(value)
            elif key in ("ctk", "ctv"):
                values[key] = _validate_kv(value, key)
            else:
                source = data["ctx_source"]
                label = ("contexto (--max-context do profile)"
                         if source.get("kind") == "profile" else "contexto (-c)")
                values[key] = _validate_ctx(
                    value, max_value=data["ctx_limits"]["ctx_max"], label=label)
        normalized[mid] = values
    return normalized


def replace_cmd_values(cmd: list, updates: dict) -> list:
    """Copia o cmd trocando apenas os valores dos flags informados."""
    out = list(cmd)
    for key, value in updates.items():
        flag = PARAM_FLAGS[key]
        idx = _flag_index(out, flag)
        if idx is None or idx + 1 >= len(out):
            raise ParamError(f"nao foi possivel localizar {flag} no cmd em memoria")
        out[idx + 1] = str(value) if key != "ctx" else str(int(value))
    return out


def apply_values_to_model(model: dict, values: dict,
                          config_dir: str | Path | None = None) -> dict:
    """Copia a definicao do modelo aplicando os valores em memoria.

    `split`/`ctk`/`ctv` (e `ctx` de llama) trocam no cmd. No coder/Strata, o
    `ctx` vive no profile ja gravado; guardamos `param_overrides.ctx` para a
    memoria do scheduler refletir o pedido sem inventar `-c` no cmd.
    """
    new_m = dict(model)
    data = extract_model_params(model, config_dir=config_dir)
    cmd_updates: dict = {}
    overrides = dict(new_m.get("param_overrides") or {})
    for key, value in values.items():
        if key == "ctx" and data["ctx_source"].get("kind") == "profile":
            overrides["ctx"] = int(value)
        else:
            cmd_updates[key] = value
    if cmd_updates:
        new_m["cmd"] = replace_cmd_values(list(model.get("cmd") or []), cmd_updates)
    if overrides:
        new_m["param_overrides"] = overrides
    return new_m


# ---------------------------------------------------------------------------
# patch do profile JSON (Strata)
# ---------------------------------------------------------------------------
def _mask_profile_ctx(data: dict, sentinel: str = "__orq_model_param__") -> dict:
    masked = deepcopy(data)
    args = masked.get("args")
    if not isinstance(args, list):
        return masked
    found = _find_arg(args, PROFILE_CTX_FLAG)
    if found is not None:
        idx = found[0]
        if str(args[idx]).startswith(PROFILE_CTX_FLAG + "="):
            args[idx] = f"{PROFILE_CTX_FLAG}={sentinel}"
        elif idx + 1 < len(args):
            args[idx + 1] = sentinel
    return masked


_PROFILE_CTX_ITEM_RE = re.compile(
    r'(?P<pre>"--max-context"\s*,\s*)(?P<val>"(?:\\.|[^"\\])*"|-?\d+)')
_PROFILE_CTX_EQ_RE = re.compile(
    r'(?P<pre>"--max-context=)(?P<val>\d+)(?P<post>")')


def _patch_profile_ctx_text(text: str, ctx_value: int, raw: Any) -> str | None:
    """Troca so o token do valor, sem reserializar o JSON (preserva o layout)."""
    matches = list(_PROFILE_CTX_ITEM_RE.finditer(text))
    if len(matches) == 1:
        m = matches[0]
        rendered = f'"{int(ctx_value)}"' if isinstance(raw, str) else str(int(ctx_value))
        return text[:m.start("val")] + rendered + text[m.end("val"):]
    eqs = list(_PROFILE_CTX_EQ_RE.finditer(text))
    if len(eqs) == 1:
        m = eqs[0]
        return text[:m.start("val")] + str(int(ctx_value)) + text[m.end("val"):]
    return None


def patch_profile_text(text: str, ctx_value: int, source: str | Path = "profile") -> str:
    """Troca **somente** `--max-context` no JSON do profile, preservando o resto.

    O caminho normal e textual: so o token do valor muda, o layout (listas
    inline, indentacao, ordem) fica intacto. Se o formato for exotico, cai para
    um round-trip JSON com indentacao de 2 espacos. Antes de devolver, reparseia
    e compara a estrutura mascarando apenas o valor alterado.
    """
    try:
        original = json.loads(text)
    except ValueError as e:
        raise ParamError(f"profile JSON invalido em {source}: {e}") from e
    if not isinstance(original, dict):
        raise ParamError(f"profile em {source} nao e um objeto JSON")
    args = original.get("args")
    if not isinstance(args, list):
        raise ParamError(f"profile em {source} sem lista `args`")
    found = _find_arg(args, PROFILE_CTX_FLAG)
    if found is None:
        raise ParamError(f"profile em {source} sem {PROFILE_CTX_FLAG}")
    idx, raw = found
    if isinstance(raw, bool) or not re.fullmatch(r"\d+", str(raw).strip()):
        raise ParamError(f"{PROFILE_CTX_FLAG} nao e inteiro em {source}: {raw!r}")
    new_text = _patch_profile_ctx_text(text, int(ctx_value), raw)
    if new_text is None:
        edited = deepcopy(original)
        eargs = edited["args"]
        if str(eargs[idx]).startswith(PROFILE_CTX_FLAG + "="):
            eargs[idx] = f"{PROFILE_CTX_FLAG}={int(ctx_value)}"
        else:
            # preserva o tipo do valor original: string no profile do coder
            eargs[idx + 1] = str(int(ctx_value)) if isinstance(raw, str) else int(ctx_value)
        if _mask_profile_ctx(edited) != _mask_profile_ctx(original):
            raise ParamError(f"a edicao alteraria outras partes do profile {source}; abortada")
        new_text = json.dumps(edited, ensure_ascii=False, indent=2)
        if text.endswith("\n"):
            new_text += "\n"
    try:
        check = json.loads(new_text)
    except ValueError as e:
        raise ParamError(f"o profile editado ficou invalido: {e}") from e
    # o texto editado tem de ser identico ao original fora do valor do ctx
    if _mask_profile_ctx(check) != _mask_profile_ctx(original):
        raise ParamError(f"a edicao alteraria outras partes do profile {source}; abortada")
    got = _find_arg(check.get("args") or [], PROFILE_CTX_FLAG)
    if got is None or str(got[1]) != str(int(ctx_value)):
        raise ParamError(f"falha ao confirmar {PROFILE_CTX_FLAG}={ctx_value} em {source}")
    return new_text


def backup_profile(path: str | Path, tag: str | None = None) -> Path:
    """Copia o profile para `<nome>.bak-modelparams-[-tag-]<timestamp>`."""
    path = Path(path)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    middle = f"{tag}-" if tag else ""
    dest = path.with_name(f"{path.name}.bak-modelparams-{middle}{stamp}")
    n = 2
    while dest.exists():
        dest = path.with_name(f"{path.name}.bak-modelparams-{middle}{stamp}-{n}")
        n += 1
    shutil.copy2(path, dest)
    return dest


# ---------------------------------------------------------------------------
# patch textual do YAML
# ---------------------------------------------------------------------------
_MODEL_KEY_RE = re.compile(r'^(?P<key>[A-Za-z0-9_.-]+)\s*:\s*(?:#.*)?$')
_CMD_KEY_RE = re.compile(r'^cmd\s*:\s*(?:#.*)?$')
_ITEM_RE = re.compile(r'^\s*-\s+(?P<rest>.*)$')


def _body(line: str) -> tuple[str, str]:
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    return line, ""


def _plain_scalar(text: str) -> str:
    """Texto de um item de lista YAML, sem comentario inline."""
    text = text.strip()
    if not text:
        return ""
    if text[0] not in ('"', "'"):
        cut = re.search(r"\s+#", text)
        if cut:
            text = text[:cut.start()].rstrip()
    return text


def _find_cmd_value_lines(lines: list[str]) -> dict[str, dict[str, int]]:
    """Mapeia {modelo: {flag: indice_da_linha_do_valor}} no YAML em bloco."""
    found: dict[str, dict[str, int]] = {}
    in_models = False
    model: str | None = None
    in_cmd = False
    cmd_indent = 0
    pending: str | None = None
    flags = set(PARAM_FLAGS.values())

    for i, raw in enumerate(lines):
        body, _ = _body(raw)
        stripped = body.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(body) - len(body.lstrip(" "))

        if not in_models:
            if indent == 0 and stripped.startswith("models:"):
                in_models = True
            continue
        if indent == 0:
            break
        if indent == 2 and not stripped.startswith("-"):
            m = _MODEL_KEY_RE.match(stripped)
            if m:
                model = m.group("key")
                found.setdefault(model, {})
                in_cmd, pending = False, None
            continue
        if model is None:
            continue
        if not in_cmd:
            if indent > 2 and _CMD_KEY_RE.match(stripped):
                in_cmd = True
                cmd_indent = indent
                pending = None
            continue
        if indent < cmd_indent or (indent == cmd_indent and not stripped.startswith("- ")):
            in_cmd, pending = False, None
            continue
        if stripped.startswith("- "):
            item = stripped[2:].strip()
            if pending is not None:
                found[model][pending] = i
                pending = None
            else:
                scalar = _plain_scalar(item)
                if scalar in flags:
                    pending = scalar
    return found


def _replace_list_item_scalar(line: str, value: str) -> str:
    body, newline = _body(line)
    m = re.match(r"^(\s*-\s+)(.*)$", body, re.S)
    if not m:
        raise ParamError("nao foi possivel editar a linha do valor no YAML")
    prefix, rest = m.groups()
    if not rest:
        raise ParamError("valor vazio no YAML")
    quote = ""
    if rest[0] == '"':
        # string double-quoted: acha o fechamento respeitando escapes
        end = 1
        while end < len(rest):
            if rest[end] == "\\":
                end += 2
                continue
            if rest[end] == '"':
                break
            end += 1
        if end >= len(rest):
            raise ParamError("string double-quoted sem fechamento no YAML")
        quote, tail = '"', rest[end + 1:]
    elif rest[0] == "'":
        end = 1
        while end < len(rest):
            if rest[end] == "'":
                if end + 1 < len(rest) and rest[end + 1] == "'":
                    end += 2
                    continue
                break
            end += 1
        if end >= len(rest):
            raise ParamError("string single-quoted sem fechamento no YAML")
        quote, tail = "'", rest[end + 1:]
    else:
        cut = re.search(r"\s+#", rest)
        tail = rest[cut.start():] if cut else ""
        quote = ""
    if quote == '"':
        rendered = json.dumps(str(value), ensure_ascii=False)
    elif quote == "'":
        rendered = "'" + str(value).replace("'", "''") + "'"
    else:
        rendered = str(value)
    return prefix + rendered + tail + newline


def _mask_params(data: dict, updates: dict) -> dict:
    """Copia o config mascarando somente os valores que serao alterados."""
    masked = deepcopy(data)
    models = masked.get("models") or {}
    for mid, fields in updates.items():
        model = models.get(mid) or {}
        cmd = list(model.get("cmd") or [])
        for key in fields:
            idx = _flag_index(cmd, PARAM_FLAGS[key])
            if idx is None or idx + 1 >= len(cmd):
                raise ParamError(f"{mid}: flag {PARAM_FLAGS[key]} nao encontrado no YAML")
            cmd[idx + 1] = "__orq_model_param__"
        model["cmd"] = cmd
    return masked


def patch_config_text(text: str, updates: dict,
                      config_dir: str | Path | None = None) -> str:
    """Grava os flags no texto YAML preservando todo o resto (inclusive comentarios).

    Depois de editar, reparseia e compara o config mascado com o original para
    provar que apenas os valores pedidos mudaram. `ctx` de modelo com profile
    (coder/Strata) nao pertence ao YAML; use `apply_config_updates`.
    """
    try:
        original = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise ParamError(f"config.yaml invalido: {e}") from e
    models = original.get("models") or {}
    normalized = validate_updates(updates, models, config_dir=config_dir)
    for mid, fields in normalized.items():
        data = extract_model_params(models[mid], config_dir=config_dir)
        if "ctx" in fields and data["ctx_source"].get("kind") == "profile":
            raise ParamError(f"{mid}: o contexto vive no profile {data['ctx_source'].get('display_path')}; "
                             "use apply_config_updates para grava-lo")
    lines = text.splitlines(keepends=True)
    spans = _find_cmd_value_lines(lines)
    for mid, fields in normalized.items():
        for key, value in fields.items():
            flag = PARAM_FLAGS[key]
            idx = spans.get(mid, {}).get(flag)
            if idx is None:
                raise ParamError(f"{mid}: nao encontrei o valor de {flag} no texto do YAML")
            lines[idx] = _replace_list_item_scalar(lines[idx], str(value))
    new_text = "".join(lines)
    try:
        new_data = yaml.safe_load(new_text) or {}
    except yaml.YAMLError as e:
        raise ParamError(f"o YAML editado ficou invalido: {e}") from e
    if _mask_params(new_data, normalized) != _mask_params(original, normalized):
        raise ParamError("a edicao alteraria outras partes do config.yaml; abortada")
    new_models = new_data.get("models") or {}
    for mid, fields in normalized.items():
        for key, value in fields.items():
            found = _find_value(list((new_models.get(mid) or {}).get("cmd") or []),
                                PARAM_FLAGS[key])
            if found is None or str(found[1]) != str(value):
                raise ParamError(f"{mid}: falha ao confirmar {PARAM_FLAGS[key]}={value} no YAML")
    return new_text


# ---------------------------------------------------------------------------
# escrita segura/backup
# ---------------------------------------------------------------------------
def _atomic_write(path: Path, text: str, mode: int | None = None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def backup_config(path: str | Path, tag: str | None = None) -> Path:
    """Copia o config para `config.yaml.bak-modelparams-[-tag-]<timestamp>`."""
    path = Path(path)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    middle = f"{tag}-" if tag else ""
    dest = path.with_name(f"{path.name}.bak-modelparams-{middle}{stamp}")
    n = 2
    while dest.exists():
        dest = path.with_name(f"{path.name}.bak-modelparams-{middle}{stamp}-{n}")
        n += 1
    shutil.copy2(path, dest)
    return dest


def apply_config_updates(config_path: str | Path, updates: dict) -> dict:
    """Valida, faz backup e grava os flags no config e/ou no profile (atômico).

    Atualiza o `config.yaml` para flags de cmd e o profile JSON para o `ctx`
    do coder/Strata. Todas as edicoes sao validadas e montadas antes de
    qualquer escrita; se uma escrita falhar, os arquivos ja gravados voltam do
    backup. Nenhum modelo e recarregado.
    """
    config_path = Path(config_path).expanduser()
    config_dir = config_path.parent
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as e:
        raise ParamError(f"nao consegui ler {config_path}: {e}") from e
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise ParamError(f"config.yaml invalido: {e}") from e
    models = data.get("models") or {}
    normalized = validate_updates(updates, models, config_dir=config_dir)

    config_updates: dict[str, dict] = {}
    profile_updates: dict[Path, dict] = {}
    for mid, fields in normalized.items():
        source = extract_model_params(models[mid], config_dir=config_dir)["ctx_source"]
        for key, value in fields.items():
            if key == "ctx" and source.get("kind") == "profile":
                path = Path(source["path"])
                slot = profile_updates.setdefault(path, {"ctx": value, "models": []})
                if slot["ctx"] != value:
                    raise ParamError(
                        f"{mid}: dois modelos apontam para o mesmo profile {path} "
                        f"com contextos diferentes ({slot['ctx']} e {value})")
                slot["models"].append(mid)
            else:
                config_updates.setdefault(mid, {})[key] = value

    new_config_text = text
    if config_updates:
        new_config_text = patch_config_text(text, config_updates, config_dir=config_dir)

    profile_plans: list[dict] = []
    for path, upd in profile_updates.items():
        try:
            old_profile = path.read_text(encoding="utf-8")
        except OSError as e:
            raise ParamError(f"nao consegui ler o profile {path}: {e}") from e
        new_profile = patch_profile_text(old_profile, upd["ctx"], path)
        profile_plans.append({
            "path": path,
            "old": old_profile,
            "new": new_profile,
            "changed": new_profile != old_profile,
            "ctx": upd["ctx"],
            "models": upd["models"],
            "backup": None,
            "sha256": hashlib.sha256(new_profile.encode("utf-8")).hexdigest(),
        })

    config_changed = new_config_text != text
    if not config_changed and not any(p["changed"] for p in profile_plans):
        return {
            "ok": True,
            "config_path": str(config_path),
            "backup": None,
            "backups": [],
            "changed": normalized,
            "config_changed": {},
            "profile_changed": {},
            "profiles": [],
            "note": "os valores pedidos ja estavam gravados",
        }

    def check_unchanged(path: Path, expected: str, label: str):
        """Aborta se outro editor gravou o arquivo entre a leitura e o Apply."""
        try:
            current = path.read_text(encoding="utf-8")
        except OSError as e:
            raise ParamError(f"nao consegui reler {label} {path}: {e}") from e
        if current != expected:
            raise ParamError(
                f"{label} {path} mudou durante a edicao; nada foi gravado. "
                "Recarregue a pagina e aplique de novo")

    written: list[tuple[Path, Path]] = []
    config_backup = None
    profile_backups: list[Path] = []
    try:
        if config_changed:
            check_unchanged(config_path, text, "config.yaml")
            config_backup = backup_config(config_path)
            mode = stat.S_IMODE(config_path.stat().st_mode)
            _atomic_write(config_path, new_config_text, mode=mode)
            written.append((config_path, config_backup))
        for plan in profile_plans:
            if not plan["changed"]:
                continue
            path = plan["path"]
            check_unchanged(path, plan["old"], "profile")
            backup = backup_profile(path)
            plan["backup"] = str(backup)
            mode = stat.S_IMODE(path.stat().st_mode)
            _atomic_write(path, plan["new"], mode=mode)
            written.append((path, backup))
            profile_backups.append(backup)
            st = path.stat()
            plan["mtime_ns"] = st.st_mtime_ns
    except Exception:
        for path, backup in reversed(written):
            with contextlib.suppress(OSError):
                shutil.copy2(backup, path)
        raise

    backups = ([config_backup] if config_backup else []) + profile_backups
    profile_changed: dict[str, dict] = {}
    for plan in profile_plans:
        for mid in plan["models"]:
            profile_changed[mid] = {
                "ctx": plan["ctx"],
                "profile": _display_path(plan["path"], config_dir),
                "backup": plan["backup"],
            }
    return {
        "ok": True,
        "config_path": str(config_path),
        "backup": str(backups[0]) if backups else None,
        "backups": [str(b) for b in backups],
        "changed": normalized,
        "config_changed": config_updates,
        "profile_changed": profile_changed,
        "profiles": [{
            "path": _display_path(p["path"], config_dir),
            "resolved_path": str(p["path"]),
            "models": p["models"],
            "ctx": p["ctx"],
            "changed": p["changed"],
            "backup": p["backup"],
            "sha256": p["sha256"],
            "mtime_ns": p.get("mtime_ns"),
        } for p in profile_plans],
    }


# ---------------------------------------------------------------------------
# baseline
# ---------------------------------------------------------------------------
def default_baseline_path(config_path: str | Path, cfg: dict | None = None) -> Path:
    custom = ((cfg or {}).get("model_params") or {}).get("baseline_path")
    if custom:
        p = Path(os.path.expanduser(str(custom)))
        if not p.is_absolute():
            p = Path(config_path).resolve().parent / p
        return p
    return Path(config_path).resolve().parent / "data" / BASELINE_NAME


def _git_commit(directory: Path) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(directory), "rev-parse", "HEAD"],
                           capture_output=True, text=True, timeout=3)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return None


def baseline_snapshot(models: dict,
                      config_dir: str | Path | None = None) -> dict[str, dict]:
    """Somente os campos editaveis, por modelo, com os valores de hoje."""
    out: dict[str, dict] = {}
    for mid, model in models.items():
        data = extract_model_params(model, config_dir=config_dir)
        values: dict = {}
        for key in PARAM_FIELDS:
            if data["supports"].get(key) and data["values"].get(key) is not None:
                values[key] = data["values"][key]
        out[mid] = values
    return out


def profile_baseline_meta(models: dict, config_dir: str | Path | None = None) -> dict:
    """Hash/mtime do profile que fornece o ctx de cada modelo (ex.: coder)."""
    base = _config_dir(config_dir)
    out: dict[str, dict] = {}
    for mid, model in models.items():
        source = extract_model_params(model, config_dir=base)["ctx_source"]
        if source.get("kind") != "profile" or not source.get("exists"):
            continue
        path = Path(source["path"])
        try:
            raw = path.read_bytes()
            st = path.stat()
        except OSError as e:
            out[mid] = {
                "path": source.get("display_path") or str(path),
                "resolved_path": str(path),
                "flag": PROFILE_CTX_FLAG,
                "ctx": source.get("value"),
                "error": str(e),
            }
            continue
        out[mid] = {
            "path": source.get("display_path") or str(path),
            "resolved_path": str(path),
            "flag": PROFILE_CTX_FLAG,
            "ctx": source.get("value"),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "mtime_ns": st.st_mtime_ns,
        }
    return out


def create_baseline(config_path: str | Path, baseline_path: str | Path | None = None,
                    force: bool = False, note: str | None = None) -> dict:
    """Cria o snapshot imutavel do estado atual. Nao altera o config."""
    config_path = Path(config_path).expanduser()
    baseline_path = Path(baseline_path).expanduser() if baseline_path else \
        default_baseline_path(config_path)
    if baseline_path.exists() and not force:
        raise ParamError(f"baseline ja existe em {baseline_path}; use force para regravar")
    try:
        text = config_path.read_text(encoding="utf-8")
        data = yaml.safe_load(text) or {}
    except OSError as e:
        raise ParamError(f"nao consegui ler {config_path}: {e}") from e
    except yaml.YAMLError as e:
        raise ParamError(f"config.yaml invalido: {e}") from e
    models = data.get("models") or {}
    if not models:
        raise ParamError("config.yaml sem `models:`")
    backup = backup_config(config_path, tag="baseline")
    rec = {
        "version": BASELINE_VERSION,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": config_path.name,
        "source_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "git_commit": _git_commit(config_path.resolve().parent),
        "config_backup": backup.name,
        "note": note or (
            "snapshot imutavel dos parametros de runtime (-ts, -ctk, -ctv, -c; "
            "no Strata/coder o ctx vem de --max-context no profile) no dia da "
            "criacao; o reset restaura apenas esses campos"),
        "models": baseline_snapshot(models, config_dir=config_path.parent),
        "profiles": profile_baseline_meta(models, config_dir=config_path.parent),
    }
    baseline_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(baseline_path, json.dumps(rec, ensure_ascii=False, indent=2) + "\n",
                  mode=0o444)
    return rec


def load_baseline(path: str | Path) -> dict | None:
    path = Path(path).expanduser()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ParamError(f"baseline invalido em {path}: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
        raise ParamError(f"baseline invalido em {path}: falta `models`")
    if data.get("version") != BASELINE_VERSION:
        raise ParamError(f"baseline em {path} tem versao {data.get('version')!r}; "
                         f"esperada {BASELINE_VERSION}")
    return data


def baseline_meta(baseline: dict | None, baseline_path: str | Path) -> dict:
    if baseline is None:
        return {"path": str(baseline_path), "exists": False}
    return {
        "path": str(baseline_path),
        "exists": True,
        "version": baseline.get("version"),
        "created_at": baseline.get("created_at"),
        "source": baseline.get("source"),
        "source_sha256": baseline.get("source_sha256"),
        "git_commit": baseline.get("git_commit"),
        "config_backup": baseline.get("config_backup"),
        "note": baseline.get("note"),
        "amended_at": baseline.get("amended_at"),
        "amendment": baseline.get("amendment"),
        "models": baseline.get("models") or {},
        "profiles": baseline.get("profiles") or {},
    }


def baseline_differences(baseline: dict | None, models: dict,
                         config_dir: str | Path | None = None) -> dict[str, list[str]]:
    """Campos em que o estado atual difere do baseline (para pintar a UI)."""
    if not baseline:
        return {mid: [] for mid in models}
    base_models = baseline.get("models") or {}
    out: dict[str, list[str]] = {}
    for mid, model in models.items():
        current = extract_model_params(model, config_dir=config_dir)
        base = base_models.get(mid) or {}
        diffs: list[str] = []
        for key in PARAM_FIELDS:
            if key not in base or base.get(key) is None:
                continue
            if not current["supports"].get(key):
                diffs.append(key)
                continue
            cur = current["values"].get(key)
            if str(cur) != str(base[key]):
                diffs.append(key)
        out[mid] = diffs
    return out


def _same_value(key: str, a, b) -> bool:
    if key == "ctx":
        try:
            return int(a) == int(b)
        except (TypeError, ValueError):
            return str(a) == str(b)
    return str(a) == str(b)


def reset_updates_from_baseline(baseline: dict, models: dict,
                                only: list[str] | None = None,
                                config_dir: str | Path | None = None
                                ) -> tuple[dict, list[dict]]:
    """Monta (updates, ignorados) para voltar aos valores do baseline."""
    base_models = baseline.get("models")
    if not isinstance(base_models, dict):
        raise ParamError("baseline sem `models`")
    selected = list(models) if not only else list(only)
    if only:
        unknown = [mid for mid in only if mid not in models]
        if unknown:
            raise ParamError(f"modelo(s) desconhecido(s): {', '.join(unknown)}")
    updates: dict[str, dict] = {}
    skipped: list[dict] = []
    for mid in selected:
        base = base_models.get(mid)
        if base is None:
            skipped.append({"model": mid, "reason": "nao existe no baseline"})
            continue
        current = extract_model_params(models[mid], config_dir=config_dir)
        fields: dict = {}
        for key in PARAM_FIELDS:
            if key not in base or base.get(key) is None:
                continue
            if not current["supports"].get(key):
                if key == "ctx" and current["ctx_source"].get("kind") == "profile":
                    reason = f"o profile nao expoe {PROFILE_CTX_FLAG} hoje"
                else:
                    reason = f"o modelo nao usa {PARAM_FLAGS[key]} hoje"
                skipped.append({"model": mid, "field": key, "reason": reason})
                continue
            if not _same_value(key, current["values"].get(key), base[key]):
                fields[key] = base[key]
        if fields:
            updates[mid] = fields
    if updates:
        updates = validate_updates(updates, models, config_dir=config_dir)
    return updates, skipped


def reset_config_to_baseline(config_path: str | Path, baseline_path: str | Path,
                             only: list[str] | None = None) -> dict:
    baseline = load_baseline(baseline_path)
    if baseline is None:
        raise ParamError(f"baseline nao encontrado em {baseline_path}; "
                         "crie com `python3 -m orq.model_params snapshot --config config.yaml`")
    config_path = Path(config_path).expanduser()
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except OSError as e:
        raise ParamError(f"nao consegui ler {config_path}: {e}") from e
    except yaml.YAMLError as e:
        raise ParamError(f"config.yaml invalido: {e}") from e
    models = data.get("models") or {}
    updates, skipped = reset_updates_from_baseline(
        baseline, models, only, config_dir=config_path.parent)
    if not updates:
        return {"ok": True, "changed": {}, "skipped": skipped,
                "backup": None, "baseline": baseline_meta(baseline, baseline_path)}
    result = apply_config_updates(config_path, updates)
    result["skipped"] = skipped
    result["baseline"] = baseline_meta(baseline, baseline_path)
    return result


# ---------------------------------------------------------------------------
# CLI: python3 -m orq.model_params snapshot --config config.yaml
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="baseline dos parametros de runtime dos modelos")
    ap.add_argument("action", choices=("snapshot", "show"))
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent.parent / "config.yaml"))
    ap.add_argument("--baseline")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--note")
    a = ap.parse_args(argv)
    baseline_path = Path(a.baseline).expanduser() if a.baseline else \
        default_baseline_path(a.config)
    try:
        if a.action == "snapshot":
            rec = create_baseline(a.config, baseline_path, force=a.force, note=a.note)
            print(json.dumps(rec, ensure_ascii=False, indent=2))
        else:
            rec = load_baseline(baseline_path)
            if rec is None:
                print(f"baseline ausente: {baseline_path}", file=__import__("sys").stderr)
                return 1
            print(json.dumps(rec, ensure_ascii=False, indent=2))
    except ParamError as e:
        print(f"erro: {e}", file=__import__("sys").stderr)
        return 2
    return 0


__all__ = [
    "PARAM_FLAGS", "PARAM_FIELDS", "KV_QUANTS", "CTX_MIN", "CTX_MAX",
    "PROFILE_CTX_FLAG", "PROFILE_CTX_MIN", "PROFILE_CTX_MAX", "PROFILE_CTX_RECOMMENDED",
    "ParamError", "extract_model_params", "model_params_view", "validate_updates",
    "validate_split", "replace_cmd_values", "apply_values_to_model", "patch_config_text",
    "patch_profile_text", "apply_config_updates", "backup_config", "backup_profile",
    "profile_path_for_model", "ctx_source_for_model", "default_baseline_path",
    "baseline_snapshot", "profile_baseline_meta", "create_baseline",
    "load_baseline", "baseline_meta", "baseline_differences", "reset_updates_from_baseline",
    "reset_config_to_baseline",
]


if __name__ == "__main__":
    raise SystemExit(main())
