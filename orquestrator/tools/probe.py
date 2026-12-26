#!/usr/bin/env python3
"""probe: mede um endpoint OpenAI-compativel (backend direto ou o agendador em :8080).

  python3 tools/probe.py --base http://127.0.0.1:18101 --model orchestrator
  python3 tools/probe.py --base http://127.0.0.1:8080 --model coder --prefill-tokens 30000

Verifica (1) tool call, (2) prefill tok/s com prompt longo (anti-cache), (3) decode tok/s em streaming.
Imprime uma linha JSON no final (para colar no registro do spike).
"""
import argparse
import json
import random
import time

import httpx

TOOL = {"type": "function", "function": {
    "name": "get_weather", "description": "Get the current weather for a city.",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}


def extra(a):
    """--think: o que um cliente manda para ligar o thinking (omp/opencode mandam algo equivalente)."""
    return {"chat_template_kwargs": {"enable_thinking": True}} if getattr(a, "think", False) else {}


def post(c, a, body, **kw):
    return c.post(a.base + "/v1/chat/completions", json={"model": a.model, **extra(a), **body},
                  timeout=a.timeout, **kw)


def test_tool(c, a):
    t0 = time.time()
    r = post(c, a, {"messages": [
        {"role": "system", "content": "You are a helpful assistant. Use tools when they apply."},
        {"role": "user", "content": "What is the weather in Paris right now? Use the tool."}],
        "tools": [TOOL], "max_tokens": a.tool_max_tokens, "temperature": 0.6})
    dt = time.time() - t0
    if r.status_code != 200:
        return {"ok": False, "why": f"HTTP {r.status_code}: {r.text[:200]}", "s": round(dt, 1)}
    choice = r.json()["choices"][0]
    msg = choice["message"]
    calls = msg.get("tool_calls") or []
    ok = bool(calls)
    args_ok = False
    if ok:
        try:
            args_ok = "city" in json.loads(calls[0]["function"]["arguments"])
        except Exception:
            pass
    content = msg.get("content") or ""
    return {"ok": ok and args_ok, "tool_calls": len(calls), "args_ok": args_ok, "s": round(dt, 1),
            "finish": choice.get("finish_reason"), "reasoning_field": bool(msg.get("reasoning_content")),
            "think_tags_in_content": "</think>" in content or "<think>" in content,
            "content_head": content[:80], "content_tail": content[-160:] if len(content) > 80 else ""}


def test_tool_reps(c, a):
    """Repete o teste de tool call: com temperatura > 0 uma amostra so nao diz nada."""
    runs = [test_tool(c, a) for _ in range(a.tool_reps)]
    ok = sum(1 for r in runs if r.get("ok"))
    fails = [r.get("why") or {k: r.get(k) for k in ("tool_calls", "finish", "reasoning_field",
                                                    "think_tags_in_content", "content_head", "content_tail")}
             for r in runs if not r.get("ok")]
    return {"ok": ok == len(runs), "ok_rate": f"{ok}/{len(runs)}", "s_each": [r.get("s") for r in runs],
            "reasoning_field": any(r.get("reasoning_field") for r in runs),
            "think_tags_in_content": any(r.get("think_tags_in_content") for r in runs), "fails": fails[:2]}


def test_prefill(c, a):
    rnd = random.Random(time.time())
    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet"]
    n_words = int(a.prefill_tokens / 2.6)   # "alpha37" ~ 2,6 tokens
    text = " ".join(rnd.choice(words) + str(rnd.randint(0, 99)) for _ in range(n_words))
    t0 = time.time()
    r = post(c, a, {"messages": [{"role": "user", "content": text + "\n\nSay OK."}], "max_tokens": 1,
                    "temperature": 0})
    dt = time.time() - t0
    if r.status_code != 200:
        return {"ok": False, "why": f"HTTP {r.status_code}: {r.text[:200]}"}
    n = r.json().get("usage", {}).get("prompt_tokens", 0)
    return {"ok": True, "prompt_tokens": n, "s": round(dt, 2), "prefill_tok_s": round(n / dt, 1) if dt else None}


def test_decode(c, a):
    body = {"model": a.model, **extra(a), "stream": True, "max_tokens": a.decode_tokens, "temperature": 0.6,
            "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": "Write a long, detailed essay about the history of the printing press."}]}
    t0, first, last, n_events, usage = time.time(), None, None, 0, {}
    with c.stream("POST", a.base + "/v1/chat/completions", json=body, timeout=a.timeout) as r:
        if r.status_code != 200:
            return {"ok": False, "why": f"HTTP {r.status_code}: {r.read()[:200]!r}"}
        for line in r.iter_lines():
            if not line.startswith("data:") or line.strip() == "data: [DONE]":
                continue
            try:
                ev = json.loads(line[5:])
            except ValueError:
                continue
            if ev.get("usage"):
                usage = ev["usage"]
            for ch in ev.get("choices") or []:
                d = ch.get("delta") or {}
                if d.get("content") or d.get("reasoning_content") or d.get("reasoning"):
                    now = time.time()
                    first = first or now
                    last = now
                    n_events += 1
    if not first or last == first:
        return {"ok": False, "why": "sem tokens"}
    toks = usage.get("completion_tokens") or n_events
    return {"ok": True, "ttft_s": round(first - t0, 2), "completion_tokens": toks,
            "decode_tok_s": round((toks - 1) / (last - first), 1)}


def test_parallel(c, a):
    """N decodes em streaming ao mesmo tempo (ex.: 3 pesquisadores): vazao por fluxo e total."""
    from concurrent.futures import ThreadPoolExecutor
    t0 = time.time()
    with ThreadPoolExecutor(a.par) as ex:
        outs = list(ex.map(lambda _: test_decode(c, a), range(a.par)))
    wall = time.time() - t0
    if not all(o.get("ok") for o in outs):
        return {"ok": False, "why": [o.get("why") for o in outs if not o.get("ok")]}
    toks = sum(o["completion_tokens"] for o in outs)
    return {"ok": True, "streams": a.par, "per_stream_tok_s": [o["decode_tok_s"] for o in outs],
            "aggregate_tok_s": round(toks / wall, 1), "wall_s": round(wall, 1)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--par", type=int, default=0, help="alem do resto, N decodes simultaneos")
    ap.add_argument("--tool-reps", type=int, default=1, help="repete o teste de tool call N vezes")
    ap.add_argument("--think", action="store_true", help="liga o thinking (chat_template_kwargs.enable_thinking)")
    ap.add_argument("--base", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--prefill-tokens", type=int, default=8000)
    ap.add_argument("--decode-tokens", type=int, default=256)
    ap.add_argument("--tool-max-tokens", type=int, default=2048)
    ap.add_argument("--timeout", type=float, default=900)
    ap.add_argument("--only", choices=["tool", "prefill", "decode", "parallel"])
    a = ap.parse_args()
    res = {"model": a.model}
    tests = [("tool", test_tool_reps if a.tool_reps > 1 else test_tool),
             ("prefill", test_prefill), ("decode", test_decode)]
    if a.par or a.only == "parallel":
        a.par = a.par or 3
        tests.append(("parallel", test_parallel))
    with httpx.Client() as c:
        for name, fn in tests:
            if a.only and a.only != name:
                continue
            try:
                res[name] = fn(c, a)
            except Exception as e:
                res[name] = {"ok": False, "why": repr(e)}
            print(f"{name:8s} {res[name]}", flush=True)
    print(json.dumps(res))


if __name__ == "__main__":
    main()
