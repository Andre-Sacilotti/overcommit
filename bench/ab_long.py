#!/usr/bin/env python3
"""A/B de decode com contexto de código, parecido com o uso de agente.

    ab_long.py MODELO NONCE OUT.jsonl

Manda 2 pedidos pelo orquestrador: o mesmo contexto (~100 mil caracteres do orq/scheduler.py) e duas tarefas, até 1500
tokens cada, temperatura 1, xhigh, seed fixa. O mesmo NONCE dá os mesmos pedidos em outro modelo. Grava por pedido os
timings do engine e o tempo por passo do modelo: passos = tokens gerados - drafts aceitos. Amostra MemAvailable e a
VRAM a cada 2 s enquanto roda.
"""
import json
import subprocess
import sys
import threading
import urllib.request
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TASKS = (
    "Rewrite the three longest functions you can see in this file so that each is split into smaller helpers. "
    "Keep the behaviour identical and show the complete new code.",
    "Explain step by step how a request is queued and how the scheduler decides to swap models. "
    "Quote the relevant lines of code for every step.",
)


def sample(stop: threading.Event, out: dict) -> None:
    while not stop.is_set():
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable"):
                out["ram"] = min(out.get("ram", 1e18), int(line.split()[1]) / 1048576)
        v = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True).stdout.split()
        for i, x in enumerate(v):
            out[f"vram{i}"] = max(out.get(f"vram{i}", 0), int(x) / 1024)
        stop.wait(2)


def main() -> None:
    model, nonce, path = sys.argv[1], sys.argv[2], Path(sys.argv[3])
    code = (REPO / "orquestrator/scheduler.py").read_text()[:100_000]
    mem, stop = {}, threading.Event()
    threading.Thread(target=sample, args=(stop, mem), daemon=True).start()
    try:
        for i, task in enumerate(TASKS):
            body = {"model": model, "max_tokens": 1500, "temperature": 1.0, "top_p": 0.95, "top_k": 20, "seed": 7 + i,
                    "reasoning_effort": "xhigh",
                    "messages": [{"role": "user", "content": f"Reference {nonce}. File scheduler.py:\n\n{code}\n\n{task}"}]}
            req = urllib.request.Request("http://127.0.0.1:8080/v1/chat/completions", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=900) as r:
                t = json.load(r)["timings"]
            steps = t["predicted_n"] - t.get("draft_n_accepted", 0)
            row = {"ts": datetime.now().isoformat(timespec="seconds"), "model": model, "task": i,
                   "prompt_n": t.get("prompt_n"), "cache_n": t.get("cache_n"), "prefill_tps": t.get("prompt_per_second"),
                   "predicted_n": t["predicted_n"], "decode_tps": t["predicted_per_second"], "draft_n": t.get("draft_n"),
                   "draft_accepted": t.get("draft_n_accepted"),
                   "ms_per_step": round(1000 * t["predicted_n"] / t["predicted_per_second"] / steps, 1),
                   "drafts_per_step": round(t.get("draft_n", 0) / steps, 2)}
            print(json.dumps(row), flush=True)
            with path.open("a") as f:
                f.write(json.dumps(row) + "\n")
    finally:
        stop.set()
        print("RAM disponivel min %.1f GiB; VRAM max %.1f / %.1f GiB" % (mem.get("ram", 0), mem.get("vram0", 0), mem.get("vram1", 0)))


if __name__ == "__main__":
    main()
