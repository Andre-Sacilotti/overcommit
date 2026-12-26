"""Guarda contra tool call que vaza como texto (Qwen3 coder em IQ1_M, engine Strata).

Sintoma (22/11, opencode, coder-img): o modelo escreve `<tool_call><function=ash>...` no `content`
(o nome certo era `shell`), o engine nao consegue converter em `tool_calls` e responde `finish: stop`
com texto. Para o cliente o agente "terminou" e nada tenta de novo.

O que este modulo faz, sem tirar o stream do raciocinio:
  1. segura so o trecho do `content` que comeca num marcador de tool call (`<tool_call>`, `<function=`);
     texto normal e raciocinio passam na hora;
  2. no fim, se nao veio `tool_calls`: tenta RESGATAR o XML (so se o nome existe em `tools` e os
     parametros obrigatorios estao la) e devolve um tool_call de verdade;
  3. se nao da para resgatar, REFAZ o pedido (ate `retries`) com o texto ruim + uma mensagem corretiva
     (nome inexistente + lista de tools), como o forge faz;
  4. se esgotar, devolve o texto como estava (comportamento de antes).

Ideias e regexes portadas do forge (https://github.com/antoinezambelli/forge, MIT,
Copyright (c) 2025-2026 Antoine Zambelli): `rescue_tool_call` / `_parse_qwen_xml_tool_calls`,
`unknown_tool_nudge` e `retry_nudge`. Diferenca de proposito: o forge trata QUALQUER resposta so de
texto como falha (e refaz 3x uma resposta final legitima); aqui so a assinatura do vazamento conta.

Perfil `glm` (`leak_format: glm` no config.yaml; coder-glm no servidor do Maya, 27/11): o parser do Maya devolve
como texto (`<tool_call>` + corpo [+ `</tool_call>`]) a chamada que nao consegue ler. Vistos no log/opencode:
`shell</arg_value><arg_key>command</arg_key><arg_value>pwd ...` (tag solta depois do nome) e
`<tool_call>shell({"command": "..."})` (estilo funcao, sem fechar). O resgate (`rescue_glm`) le esses formatos, o
nativo do GLM e JSON; nem o forge nem o perfil Qwen leem. Como o GLM tambem pode CITAR `<tool_call>` numa resposta
(ele trabalha nos proprios engines), o perfil tem um veredito (`glm_call_verdict`): so trata como vazamento o marcador
seguido de algo com cara de chamada; o resto volta a sair como texto, sem nova tentativa.
"""
from __future__ import annotations

import contextlib
import json
import re
import uuid
from typing import AsyncIterator, Callable

import httpx

LEAK_MARKERS = ("<tool_call>", "<function=")

# Regexes do forge (prompts/templates.py).
_FUNCTION_RE = re.compile(r"<function=([^>\s]+)>(.*?)</function>", re.DOTALL)
_PARAMETER_RE = re.compile(
    r"<parameter=([^>\s]+)>(.*?)(?:</parameter>|(?=<parameter=)|(?=</function>)|$)", re.DOTALL)
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)

Emit = Callable[..., None]


# MiroThinker (researcher): foi treinado em <use_mcp_tool>, e as vezes inventa uma tool que nao existe
# (visto 22/11 no opencode: server `opencode`, tool `models`) ou fecha a tag errada.
MIRO_MARKERS = ("<use_mcp_tool>", "<tool_call>", "<tools>")

_MIRO_TOOL_NAME_RE = re.compile(r"<tool_name>\s*([^<\s]+)", re.IGNORECASE)
_MIRO_JSON_NAME_RE = re.compile(r"<tool_call>\s*\{[^{}]*?\"name\"\s*:\s*\"([^\"]+)\"", re.DOTALL)


def has_leak(text: str, markers: tuple[str, ...] = LEAK_MARKERS) -> bool:
    return isinstance(text, str) and any(m in text for m in markers)


def tool_specs(tools: list | None) -> dict[str, dict]:
    """nome -> `function` do schema OpenAI."""
    out: dict[str, dict] = {}
    for tool in tools or []:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            out[fn["name"]] = fn
    return out


def _coerce(prop: dict | None, value: str):
    """Valor de <parameter> chega como string; converte pelo tipo do schema (o forge delega ao Pydantic)."""
    kind = (prop or {}).get("type")
    try:
        if kind == "integer":
            return int(value.strip())
        if kind == "number":
            return float(value.strip())
        if kind == "boolean":
            low = value.strip().lower()
            if low in ("true", "false"):
                return low == "true"
        if kind in ("array", "object"):
            return json.loads(value)
    except (ValueError, TypeError):
        pass
    return value


def rescue(text: str, tools: list | None) -> list[dict]:
    """Extrai tool calls validas do XML vazado. So aceita nome existente e parametros obrigatorios presentes."""
    specs = tool_specs(tools)
    if not specs:
        return []
    lowered = {name.lower(): name for name in specs}
    cleaned = _THINK_RE.sub("", text or "")
    calls: list[dict] = []
    for m in _FUNCTION_RE.finditer(cleaned):
        raw = m.group(1).strip()
        name = raw if raw in specs else lowered.get(raw.lower())
        if name is None:
            continue
        schema = specs[name].get("parameters") or {}
        props = schema.get("properties") or {}
        args: dict = {}
        for pm in _PARAMETER_RE.finditer(m.group(2)):
            value = pm.group(2)
            if value.startswith("\n"):          # igual ao parser de referencia do Qwen
                value = value[1:]
            if value.endswith("\n"):
                value = value[:-1]
            key = pm.group(1).strip()
            args[key] = _coerce(props.get(key), value)
        if any(req not in args for req in (schema.get("required") or [])):
            continue
        calls.append({"id": f"call_{uuid.uuid4().hex[:24]}", "type": "function",
                      "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}})
    return calls


def nudge(text: str, tools: list | None) -> str:
    """Mensagem corretiva (forge: unknown_tool_nudge / retry_nudge)."""
    names = ", ".join(tool_specs(tools)) or "(nenhuma)"
    bad = next((m.group(1).strip() for m in _FUNCTION_RE.finditer(text or "")), None)
    if bad is not None and bad not in tool_specs(tools):
        return (f"Tool '{bad}' does not exist. Available tools: {names}. "
                "Call one of them with a valid tool call.")
    return ("Your previous tool call was malformed and could not be run. "
            f"Available tools: {names}. Re-emit it as a valid tool call.")


def miro_nudge(text: str, tools: list | None) -> str:
    """Mensagem corretiva para o Miro: nome da tool inexistente ou bloco malformado, com o formato exigido."""
    specs = tool_specs(tools)
    names = ", ".join(specs) or "(none)"
    m = _MIRO_TOOL_NAME_RE.search(text or "") or _MIRO_JSON_NAME_RE.search(text or "")
    bad = m.group(1).strip() if m else None
    fmt = ('Emit exactly one block: <tool_call>{"name": "<tool-name>", "arguments": {...valid JSON...}}</tool_call>. '
           "If you already have enough information, answer the user directly instead of calling a tool.")
    if bad and bad.lower() not in {n.lower() for n in specs}:
        return f"Tool '{bad}' does not exist. Available tools: {names}. {fmt}"
    return f"Your previous tool call was malformed and could not be run. Available tools: {names}. {fmt}"


# ---------- GLM-5.3 (coder-glm, servidor do Maya) ----------

GLM_MARKERS = ("<tool_call>", "<arg_key>", "<function=")

_GLM_PAIR_RE = re.compile(
    r"<arg_key>\s*(.*?)\s*</arg_key>\s*<arg_value>(.*?)(?:</arg_value>|(?=<arg_key>)|(?=</tool_call>)|$)", re.DOTALL)
_GLM_NAME_RE = re.compile(r"\s*([A-Za-z_][\w.\-]*)")
_GLM_OBVIOUS_RE = re.compile(r"<tool_call>\s*(?:\{|<function=)|<arg_key>\s*[\w.\-]+\s*</arg_key>|<function=[^>\s]+>")
_GLM_HEAD_RE = re.compile(
    r"<tool_call>\s*([A-Za-z_][\w.\-]*)\s*(\(|\{|<arg_key>|<arg_value>|</arg_value>|</arg_key>|</tool_call>|<)?",
    re.DOTALL)
_GLM_CALL_SYNTAX = ("(", "{", "<arg_key>", "<arg_value>", "</arg_value>", "</arg_key>")
# caracteres depois do marcador ate o veredito no stream (um nome de tool nunca chega perto disto)
DECIDE_AT = 80


def _resolve_name(raw: str | None, specs: dict[str, dict]) -> str | None:
    """Nome escrito pelo modelo -> nome real da tool (exato, sem caixa, ou sem prefixo `functions.`)."""
    if not raw:
        return None
    raw = raw.strip()
    lowered = {name.lower(): name for name in specs}
    for cand in (raw, raw.rsplit(".", 1)[-1]):
        if cand in specs:
            return cand
        if cand.lower() in lowered:
            return lowered[cand.lower()]
    return None


def _json_prefix(text: str):
    """O primeiro valor JSON no inicio de `text` (o resto, como `)` ou `</tool_call>`, fica de fora)."""
    try:
        return json.JSONDecoder().raw_decode(text)[0]
    except ValueError:
        return None


def _glm_blocks(text: str) -> list[str]:
    cleaned = _THINK_RE.sub("", text or "")
    if "<tool_call>" not in cleaned:
        return [cleaned]
    return [seg.split("</tool_call>", 1)[0] for seg in cleaned.split("<tool_call>")[1:]]


def _glm_one(body: str, tools: list | None, specs: dict[str, dict]) -> dict | None:
    """Um corpo de chamada -> tool call OpenAI, ou None se nao da para ler com seguranca."""
    body = body.strip()
    if body.startswith("<function="):
        got = rescue(body, tools)
        return got[0] if len(got) == 1 else None
    if body.startswith("{"):                                    # {"name": ..., "arguments": {...}}
        obj = _json_prefix(body)
        if not isinstance(obj, dict):
            return None
        raw = obj.get("name") or obj.get("tool")
        args = obj.get("arguments", obj.get("args", obj.get("parameters", {})))
        if isinstance(args, str):
            args = _json_prefix(args.strip())
    else:
        m = _GLM_NAME_RE.match(body)
        if not m:
            return None
        raw, rest = m.group(1), body[m.end():].lstrip()
        if rest.startswith("("):                                # shell({"command": ...}) / shell()
            inner = rest[1:].lstrip()
            args = {} if inner.startswith(")") else _json_prefix(inner)
        elif rest.startswith("{"):                              # shell {"command": ...}
            args = _json_prefix(rest)
        else:                                                   # nativo, com ou sem tags soltas
            name = _resolve_name(raw, specs)
            props = ((specs.get(name) or {}).get("parameters") or {}).get("properties") or {}
            args = {}
            for pm in _GLM_PAIR_RE.finditer(rest):
                value = pm.group(2)
                if value.startswith("\n"):
                    value = value[1:]
                if value.endswith("\n"):
                    value = value[:-1]
                key = pm.group(1).strip()
                args[key] = _coerce(props.get(key), value)
    name = _resolve_name(raw if isinstance(raw, str) else None, specs)
    if name is None or not isinstance(args, dict):
        return None
    required = ((specs[name].get("parameters") or {}).get("required")) or []
    if any(req not in args for req in required):
        return None
    return {"id": f"call_{uuid.uuid4().hex[:24]}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def rescue_glm(text: str, tools: list | None) -> list[dict]:
    """Tool calls do texto vazado pelo GLM. Tudo ou nada: se um bloco nao da para ler, nenhum vai (refaz)."""
    specs = tool_specs(tools)
    if not specs:
        return []
    calls = []
    for body in _glm_blocks(text):
        call = _glm_one(body, tools, specs)
        if call is None:
            return []
        calls.append(call)
    return calls


def glm_call_verdict(text: str, final: bool, tools: list | None = None) -> bool:
    """`text` comeca num marcador: e uma tentativa de chamada (True) ou o GLM so citou a tag (False)?

    `final`: o stream acabou (um `<tool_call>shell` sem mais nada no fim conta como chamada cortada)."""
    if _GLM_OBVIOUS_RE.match(text):
        return True
    m = _GLM_HEAD_RE.match(text)
    if not m:
        return False
    nxt = m.group(2)
    if nxt in _GLM_CALL_SYNTAX:
        return True
    if _resolve_name(m.group(1), tool_specs(tools)) is None:
        return False
    return nxt is not None or (final and m.end() == len(text.rstrip()))


def _first_name(text: str) -> str | None:
    body = (_glm_blocks(text) or [""])[0].strip()
    if body.startswith("<function="):
        m = _FUNCTION_RE.search(body) or re.match(r"<function=([^>\s]+)", body)
        return m.group(1) if m else None
    if body.startswith("{"):
        obj = _json_prefix(body)
        return (obj.get("name") or obj.get("tool")) if isinstance(obj, dict) else None
    m = _GLM_NAME_RE.match(body)
    return m.group(1) if m else None


def glm_nudge(text: str, tools: list | None) -> str:
    """Mensagem corretiva para o GLM: tool inexistente, ou o formato nativo com um exemplo da propria tool."""
    specs = tool_specs(tools)
    names = ", ".join(specs) or "(none)"
    raw = _first_name(text)
    name = _resolve_name(raw, specs)
    if raw and name is None:
        return f"Tool '{raw}' does not exist. Available tools: {names}. Call one of them with a valid tool call."
    tool = name or next(iter(specs), "TOOL")
    params = list(((specs.get(tool) or {}).get("parameters") or {}).get("required") or []) or ["PARAM"]
    example = "<tool_call>" + tool + "".join(
        f"<arg_key>{p}</arg_key><arg_value>...</arg_value>" for p in params) + "</tool_call>"
    return ("Your previous tool call was malformed and could not be run. Write it again in this exact format, "
            "one <arg_key>/<arg_value> pair per parameter (not name({...}) and not a JSON object): "
            f"{example}. Available tools: {names}.")


# formato do vazamento por modelo (`leak_format` no config.yaml)
LEAK_FORMATS: dict[str, dict] = {
    "qwen": {"markers": LEAK_MARKERS, "rescuer": rescue, "nudger": nudge, "verdict": None},
    "glm": {"markers": GLM_MARKERS, "rescuer": rescue_glm, "nudger": glm_nudge, "verdict": glm_call_verdict},
}


def leak_index(text: str, markers: tuple[str, ...], verdict=None, tools: list | None = None) -> int | None:
    """Posicao do primeiro marcador que e vazamento de verdade (com `verdict`, pula as citacoes)."""
    if not isinstance(text, str):
        return None
    pos = 0
    while True:
        hits = [i for i in (text.find(m, pos) for m in markers) if i >= 0]
        if not hits:
            return None
        i = min(hits)
        if verdict is None or verdict(text[i:], True, tools):
            return i
        pos = i + 1


class ContentHold:
    """Retem o `content` a partir do primeiro marcador; o resto sai na hora.

    Segura tambem o final que ainda pode virar um marcador (`<tool_c`), para nao vazar metade de uma tag.
    Com `verdict` (perfil glm), o marcador so fica retido ate DECIDE_AT caracteres: se nao tem cara de chamada,
    o texto volta a sair e a busca continua depois dele.
    """

    def __init__(self, markers: tuple[str, ...] = LEAK_MARKERS, verdict=None, tools: list | None = None,
                 decide_at: int = DECIDE_AT) -> None:
        self.markers, self.verdict, self.tools, self.decide_at = markers, verdict, tools, decide_at
        self.pending = ""
        self.leak = False
        self.confirmed = verdict is None

    def push(self, text: str) -> str:
        if self.leak:
            self.pending += text
            return "" if self.confirmed else self._decide(final=False)
        buf = self.pending + text
        hits = [i for i in (buf.find(m) for m in self.markers) if i >= 0]
        if hits:
            idx = min(hits)
            self.leak, self.pending = True, buf[idx:]
            return buf[:idx] + ("" if self.confirmed else self._decide(final=False))
        keep = 0
        for marker in self.markers:
            for k in range(min(len(marker) - 1, len(buf)), 0, -1):
                if buf.endswith(marker[:k]):
                    keep = max(keep, k)
                    break
        self.pending = buf[len(buf) - keep:] if keep else ""
        return buf[:len(buf) - keep]

    def _decide(self, final: bool) -> str:
        if not final and len(self.pending) < self.decide_at:
            return ""
        if self.verdict(self.pending, final, self.tools):
            self.confirmed = True
            return ""
        marker = next(m for m in self.markers if self.pending.startswith(m))
        rest = self.pending[len(marker):]
        self.leak, self.pending = False, ""
        return marker + self.push(rest)

    def finish(self) -> str:
        """Fim do stream: marcador ainda sem veredito e julgado com o que veio; o texto que nao e chamada sai."""
        out = ""
        while self.leak and not self.confirmed:
            out += self._decide(final=True)
        return out

    def release(self) -> str:
        """Fim do stream sem vazamento: devolve o pedaco que ficou retido por precaucao."""
        if self.leak:
            return ""
        out, self.pending = self.pending, ""
        return out


def _line(obj) -> bytes:
    return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode()


def _chunk(base: dict, delta: dict, finish: str | None = None) -> dict:
    return {"id": base.get("id") or f"chatcmpl-{uuid.uuid4().hex[:12]}", "object": "chat.completion.chunk",
            "created": base.get("created") or 0, "model": base.get("model") or "",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _retry_messages(history: list, bad_text: str, tools: list | None,
                    nudger: Callable[[str, list | None], str] = nudge) -> list:
    return history + [{"role": "assistant", "content": bad_text},
                      {"role": "user", "content": nudger(bad_text, tools)}]


async def guarded_sse(r: httpx.Response, *, client: httpx.AsyncClient, url: str, body: dict, retries: int,
                      emit: Emit | None = None, markers: tuple[str, ...] = LEAK_MARKERS,
                      rescuer: Callable[[str, list | None], list[dict]] = rescue,
                      nudger: Callable[[str, list | None], str] = nudge,
                      verdict=None) -> AsyncIterator[bytes]:
    """Reescreve o SSE do engine: raciocinio e texto normal ao vivo; vazamento resgatado ou refeito.

    `markers`/`rescuer`/`nudger`/`verdict`: o formato do vazamento (LEAK_FORMATS; padrao: Qwen coder)."""
    emit = emit or (lambda *a, **k: None)
    tools = body.get("tools")
    history = list(body.get("messages") or [])
    cur, attempt = r, 0
    try:
        while True:
            hold, emitted = ContentHold(markers, verdict, tools), ""
            finish_obj, tail, has_tc, base = None, [], False, {}
            async for line in cur.aiter_lines():
                if not line.strip():
                    continue
                if not line.startswith("data:"):
                    yield (line + "\n\n").encode()        # comentario/keepalive
                    continue
                data = line[5:].strip()
                if finish_obj is not None or data == "[DONE]":
                    tail.append(line)                      # usage e [DONE] depois do finish
                    continue
                try:
                    obj = json.loads(data)
                except ValueError:
                    yield (line + "\n\n").encode()
                    continue
                base = {k: obj.get(k) for k in ("id", "created", "model")}
                choices = obj.get("choices") or []
                if not choices:
                    yield (line + "\n\n").encode()
                    continue
                ch = choices[0]
                delta = ch.get("delta") or {}
                if delta.get("tool_calls"):
                    has_tc = True
                    held = hold.finish() + hold.release()
                    if held:
                        yield _line(_chunk(base, {"content": held}))
                content = delta.get("content")
                changed = False
                if isinstance(content, str) and content and not has_tc:
                    out = hold.push(content)
                    emitted += out
                    if out != content:
                        changed = True
                        delta = {k: v for k, v in delta.items() if k != "content"}
                        if out:
                            delta["content"] = out
                if ch.get("finish_reason"):
                    if changed:
                        obj = {**obj, "choices": [{**ch, "delta": delta}]}
                    finish_obj = obj
                    continue
                if changed:
                    if not delta:
                        continue                            # chunk so com o trecho retido: some
                    obj = {**obj, "choices": [{**ch, "delta": delta}]}
                    yield _line(obj)
                else:
                    yield (line + "\n\n").encode()

            if not has_tc:
                pre = hold.finish()                         # marcador sem veredito: julgado agora
                if pre:
                    emitted += pre
                    yield _line(_chunk(base, {"content": pre}))
            if has_tc or not hold.leak:
                rest = hold.release()
                if rest:
                    yield _line(_chunk(base, {"content": rest}))
                if finish_obj is not None:
                    yield _line(finish_obj)
                for t in tail:
                    yield (t + "\n\n").encode()
                return

            leaked = hold.pending
            calls = rescuer(leaked, tools)
            if calls:
                emit("rescued", attempt=attempt, tools=[c["function"]["name"] for c in calls])
                yield _line(_chunk(base, {"tool_calls": [{**c, "index": i} for i, c in enumerate(calls)]}))
                if finish_obj is not None:
                    fin = json.loads(json.dumps(finish_obj))
                    fin["choices"][0]["finish_reason"] = "tool_calls"
                    yield _line(fin)
                else:
                    yield _line(_chunk(base, {}, "tool_calls"))
                for t in tail:
                    yield (t + "\n\n").encode()
                return

            if attempt < retries:
                attempt += 1
                emit("retry", attempt=attempt, text=leaked[:160])
                history = _retry_messages(history, emitted + leaked, tools, nudger)
                yield b": leak-retry\n\n"
                try:
                    nxt = await client.send(client.build_request("POST", url, json={**body, "messages": history}),
                                            stream=True)
                    if nxt.status_code != 200:
                        await nxt.aclose()
                        raise httpx.HTTPError(f"retry HTTP {nxt.status_code}")
                except httpx.HTTPError as e:
                    emit("retry_failed", attempt=attempt, error=repr(e))
                    nxt = None
                if nxt is not None:
                    if cur is not r:
                        await cur.aclose()
                    cur = nxt
                    continue

            emit("exhausted", attempts=attempt, text=leaked[:160])
            yield _line(_chunk(base, {"content": leaked}))
            if finish_obj is not None:
                yield _line(finish_obj)
            for t in tail:
                yield (t + "\n\n").encode()
            return
    finally:
        if cur is not r:
            with contextlib.suppress(Exception):
                await cur.aclose()


async def guard_json(client: httpx.AsyncClient, url: str, body: dict, payload: dict, retries: int,
                     emit: Emit | None = None, *, markers: tuple[str, ...] = LEAK_MARKERS,
                     rescuer: Callable[[str, list | None], list[dict]] = rescue,
                     nudger: Callable[[str, list | None], str] = nudge,
                     normalize: Callable[[dict], dict] | None = None, verdict=None) -> dict:
    """Mesma logica para respostas sem stream.

    `markers`/`rescuer`/`nudger`/`verdict` trocam a assinatura do vazamento (padrao: Qwen coder). `normalize` roda
    em cada resposta REFEITA antes de olhar o vazamento (o Miro normaliza o payload inteiro, nao so o content).
    Com `verdict`, o resgate le so a partir do primeiro marcador que e chamada de verdade.
    """
    emit = emit or (lambda *a, **k: None)
    tools = body.get("tools")
    history = list(body.get("messages") or [])
    for attempt in range(retries + 1):
        choices = payload.get("choices") or []
        message = (choices[0] or {}).get("message") if choices else None
        if not isinstance(message, dict) or message.get("tool_calls"):
            return payload
        content = message.get("content") if isinstance(message.get("content"), str) else ""
        cut = leak_index(content, markers, verdict, tools)
        if cut is None:
            return payload
        calls = rescuer(content[cut:] if verdict is not None else content, tools)
        if calls:
            emit("rescued", attempt=attempt, tools=[c["function"]["name"] for c in calls])
            message["content"] = content[:cut].strip() or None
            message["tool_calls"] = calls
            choices[0]["finish_reason"] = "tool_calls"
            return payload
        if attempt == retries:
            emit("exhausted", attempts=attempt, text=content[:160])
            return payload
        emit("retry", attempt=attempt + 1, text=content[:160])
        history = history + [{"role": "assistant", "content": content},
                             {"role": "user", "content": nudger(content, tools)}]
        try:
            r = await client.post(url, json={**body, "messages": history})
            if r.status_code != 200:
                raise httpx.HTTPError(f"retry HTTP {r.status_code}")
            nxt = r.json()
        except (httpx.HTTPError, ValueError) as e:
            emit("retry_failed", attempt=attempt + 1, error=repr(e))
            return payload
        if isinstance(nxt, dict):
            payload = normalize(nxt) if normalize else nxt
    return payload
