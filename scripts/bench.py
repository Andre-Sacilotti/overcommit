#!/usr/bin/env python3
"""Mede decode e prefill de um modelo pelo orquestrador (o caminho de produção) e testa a visão.

    bench.py MODELO [--short 3] [--long 100000] [--image] [--out bench/AAAA-MM-DD.jsonl]

- decode curto: N pedidos com prompt curto, temperatura 1, 512 tokens; tok/s de decode do próprio engine.
- longo: um prompt único de ~LONG tokens (texto em inglês gerado com semente e um marcador aleatório no início, para não
  aproveitar nada do cache de conversa) e 256 tokens de resposta: dá o prefill e o decode nesse contexto.
- visão: uma imagem 512x512 com 4 quadrantes (vermelho, verde, azul, amarelo); confere as cores na resposta.

Os números vêm dos `timings` que o engine devolve (prompt_per_second e predicted_per_second, os mesmos que o
orquestrador grava no orq.db). Carrega o modelo se precisar (o orquestrador troca sozinho). Não rode com alguém
usando os modelos: os números saem misturados e você atrasa a pessoa.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import random
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

HOST = "http://127.0.0.1:8080"
WORDS = ("the river city old new light ship harbor keeper night storm stone tower lamp sea coast wind morning evening "
         "people built small large bright dark long short north south east west road bridge market school garden "
         "village winter summer spring autumn rain snow cloud field forest mountain valley island story letter book "
         "window door table chair bread water fire iron glass paper wood music voice friend teacher worker doctor "
         "farmer sailor child family history engine machine signal record report careful quiet sudden distant "
         "ancient modern simple strange honest heavy gentle rapid narrow wide golden silver green blue red yellow").split()
VERBS = "watched carried opened closed found lost kept moved painted counted followed crossed repaired described".split()


def text_of(n_words: int, seed: int) -> str:
    rnd = random.Random(seed)
    out, words = [], 0
    while words < n_words:
        s = [rnd.choice(WORDS).capitalize()] + [rnd.choice(WORDS) for _ in range(rnd.randint(2, 6))] + \
            [rnd.choice(VERBS)] + [rnd.choice(WORDS) for _ in range(rnd.randint(3, 9))]
        out.append(" ".join(s) + rnd.choice([".", ".", ".", "?", "!"]))
        words += len(s)
        if rnd.random() < 0.12:
            out.append("\n\n")
    return " ".join(out)


def quad_png() -> bytes:
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (512, 512))
    d = ImageDraw.Draw(im)
    for x, y, c in [(0, 0, "red"), (256, 0, "green"), (0, 256, "blue"), (256, 256, "yellow")]:
        d.rectangle([x, y, x + 255, y + 255], fill=c)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def chat(model: str, content, max_tokens: int, temperature: float = 1.0, timeout: float = 1800) -> dict:
    body = {"model": model, "messages": [{"role": "user", "content": content}], "max_tokens": max_tokens,
            "temperature": temperature, "stream": True, "stream_options": {"include_usage": True}}
    req = urllib.request.Request(f"{HOST}/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    first = None
    text, reasoning, timings, usage = [], [], {}, {}
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for line in r:
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                break
            obj = json.loads(data)
            if isinstance(obj.get("timings"), dict):
                timings = obj["timings"]
            if isinstance(obj.get("usage"), dict):
                usage = obj["usage"]
            for ch in obj.get("choices") or []:
                delta = ch.get("delta") or {}
                if delta.get("content"):
                    first = first or time.time()
                    text.append(delta["content"])
                if delta.get("reasoning_content") or delta.get("reasoning"):
                    first = first or time.time()
                    reasoning.append(delta.get("reasoning_content") or delta.get("reasoning"))
    return {"wall_s": round(time.time() - t0, 2), "ttft_s": round(first - t0, 2) if first else None,
            "timings": timings, "usage": usage, "content": "".join(text), "reasoning_chars": len("".join(reasoning))}


def row(model: str, kind: str, r: dict, **extra) -> dict:
    t = r["timings"]
    return {"ts": datetime.now().isoformat(timespec="seconds"), "model": model, "kind": kind,
            "prompt_n": t.get("prompt_n"), "cache_n": t.get("cache_n"), "prefill_tps": t.get("prompt_per_second"),
            "predicted_n": t.get("predicted_n"), "decode_tps": t.get("predicted_per_second"),
            "draft_n": t.get("draft_n"), "draft_accepted": t.get("draft_n_accepted"),
            "wall_s": r["wall_s"], "ttft_s": r["ttft_s"], **extra}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("model")
    ap.add_argument("--short", type=int, default=3, help="pedidos de decode curto (0 = pula)")
    ap.add_argument("--long", type=int, default=100000, help="tamanho aproximado do prompt longo em tokens (0 = pula)")
    ap.add_argument("--image", action="store_true", help="testa a visão")
    ap.add_argument("--out", default=None, help="acrescenta os resultados neste .jsonl")
    a = ap.parse_args()
    rows = []
    nonce = random.randrange(10**9)

    def emit(r: dict) -> None:
        rows.append(r)
        print(json.dumps(r, ensure_ascii=False), flush=True)

    if a.image:
        uri = "data:image/png;base64," + base64.b64encode(quad_png()).decode()
        r = chat(a.model, [{"type": "image_url", "image_url": {"url": uri}},
                           {"type": "text", "text": f"[{nonce}] The image has four quadrants. Name the color of each one, "
                                                    "in this order: top-left, top-right, bottom-left, bottom-right."}],
                 max_tokens=4096, temperature=0.6)
        ans = r["content"].lower()
        pos = [ans.find(c) for c in ("red", "green", "blue", "yellow")]
        ok = all(p >= 0 for p in pos) and pos == sorted(pos)
        emit(row(a.model, "image", r, ok=ok, answer=r["content"].strip()[:300]))

    for i in range(a.short):
        r = chat(a.model, f"[{nonce}-{i}] Write a long, detailed essay about the history of lighthouses, from the "
                          "ancient world to automated beacons. Keep writing until you are stopped.", max_tokens=512)
        emit(row(a.model, "decode_short", r))

    if a.long:
        body = text_of(int(a.long / 1.10), seed=nonce)   # ~1,1 token por palavra (medido no Qwen4: 80K palavras = 87,8K tokens)
        prompt = (f"Reference {nonce}. Below is a long generated text.\n\n{body}\n\n"
                  "Write a 200-word summary of the text above, then list ten words that appear in it.")
        r = chat(a.model, prompt, max_tokens=256)
        emit(row(a.model, "long", r))

    if a.out:
        out = Path(a.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("a", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return 0 if all(r.get("ok", True) for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
