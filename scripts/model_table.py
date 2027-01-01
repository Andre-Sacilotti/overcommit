#!/usr/bin/env python3
"""Gera MODELS.md: a tabela dos modelos do orquestrador.

Junta três fontes:
  1. a configuração (orquestrator/config.yaml + engine-configs/ deste repo): engine, GPUs, contexto, KV, slots, cache,
     draft, visão, descarga ociosa;
  2. os benchmarks anotados à mão (manifest/bench.yaml);
  3. a produção: ~/.local/state/orquestrator/orq.db, aberto só para leitura, e só as tabelas `requests` (métricas de
     cada pedido, sem conteúdo) e `swaps` (tempo de carga). Sem o banco, essa parte fica vazia.

Uso: python3 scripts/model_table.py [--db PATH] [--out MODELS.md]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import statistics
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
LIVE_ROOT = "/home/user/strata/"
MIN_DECODE_TOKENS = 128      # pedido conta no decode se gerou ao menos isto
MIN_PREFILL_TOKENS = 2048    # pedido conta no prefill se leu ao menos isto de tokens novos (fora do cache)


def engine_config_path(cmd: list[str]) -> Path:
    live = cmd[cmd.index("--config") + 1]
    if live.startswith(LIVE_ROOT):
        return REPO / "engine-configs" / live.removeprefix(LIVE_ROOT)
    path = Path(live)
    if path.exists():                    # engine fora de ~/strata (ex.: mutratta), lido do PC
        return path
    return REPO / "engine-configs" / live.removeprefix("/home/user/")


def arg(args: list[str], name: str, default=None):
    return args[args.index(name) + 1] if name in args else default


def ctx_k(n) -> str:
    """contexto em milhares de tokens, como nos nomes dos modelos (262144 -> 262K)"""
    return f"{round(int(n) / 1000)}K"


def kib_k(n) -> str:
    """posições em K de 1024 (32768 -> 32K)"""
    return f"{int(n) // 1024}K"


def structure(name: str, entry: dict) -> dict:
    ec = json.loads(engine_config_path(entry["cmd"]).read_text())
    a, env = ec.get("args", []), ec.get("env", {})
    raw_exe = ec["exe"]
    exe = raw_exe.removeprefix(LIVE_ROOT) if raw_exe.startswith(LIVE_ROOT) else raw_exe.removeprefix("/home/user/")
    s = {"engine": f"`{exe}`", "gpus": "+".join(str(g) for g in ec.get("gpu", [])),
         "ctx": ctx_k(arg(a, "--max-context") or arg(a, "--ctx")), "slots": str(entry.get("max_inflight", 1)),
         "vision": ("sim, " + ("GPU" if ec["vision"].get("gpu") else "CPU")) if isinstance(ec.get("vision"), dict) else "não"}
    idle = entry.get("idle_unload_s")
    s["idle"] = "nunca" if idle is None else f"{idle} s"
    if "maya-ik2" in exe:
        s["kv"] = env.get("IK2_KV", "f16") + " (VRAM)"
        if env.get("IK2_PARK") == "1":
            disk = " + disco" if env.get("IK2_PARK_DISK") else ""
            s["cache"] = f"park por sessão, {env.get('IK2_PARK_N', '2')} conversas (RAM pinada{disk})"
        else:
            s["cache"] = "—"
        d = arg(a, "--draft")
        s["draft"] = f"DSpark `{os.path.basename(d)}`" if d else "—"
        if env.get("IK2_DRAFT_Q4") == "1":
            s["draft"] += " (Q4)"
    elif "maya-nemochonk" in exe:
        kv = arg(a, "--kv", "q8")
        stream = arg(a, "--kv-streaming")
        s["kv"] = f"{kv}, streaming {stream}" if stream else kv
        s["cache"] = "—"
        if env.get("MAYA_NC_SLOT_KEEP") == "1":
            mib = int(env.get("MAYA_NC_SLOT_MIB", "0"))
            s["cache"] = f"{env.get('MAYA_NC_SLOT_CAP', '4')} conversas além da ativa ("
            s["cache"] += f"{mib:,} MiB na RAM".replace(",", ".") if mib else "RAM sem limite"
            if env.get("MAYA_NC_SLOT_DISK"):
                s["cache"] += f" + {int(env.get('MAYA_NC_SLOT_DISK_MIB', '16384')) // 1024} GiB no SSD"
            s["cache"] += ")"
        draft = arg(a, "--drafting", "auto")
        per = env.get("MAYA_NC_PERIODIC_DRAFT")
        s["draft"] = f"{draft} (cópia periódica {per})" if draft == "lookup" and per else draft
        if "--mmproj" in a:
            s["vision"] = "sim, GPU sob demanda (Pixtral no engine, 0 MiB residente)"
        s["gpus"] += f" (TP híbrido, {arg(a, '--cpu-threads', '?')} threads CPU)"
    elif ec.get("arch") == "muse-glimmer":   # mutratta (glimmer): DFlash no --draft, KV q4_1
        kv = arg(a, "--kv", "f16")
        s["kv"] = f"{kv} (VRAM)"
        s["cache"] = "—"
        d = arg(a, "--draft")
        s["draft"] = f"DFlash `{os.path.basename(d)}`" if d else "—"
    else:  # strata
        kv = arg(a, "--kv", "f16")
        res = arg(a, "--kv-resident")
        s["kv"] = f"{kv}, últimas {kib_k(res)} na VRAM + resto em RAM pinada" if res else f"{kv} (VRAM)"
        cc = arg(a, "--conversation-cache-mib")
        s["cache"] = f"{int(cc):,} MiB de conversas na RAM".replace(",", ".") if cc else "—"
        ssd = arg(a, "--conversation-spill-mib") if "--conversation-spill-dir" in a else None
        if ssd:
            s["cache"] += f" + {int(ssd) // 1024} GiB no SSD" + (", sobrevive a restart" if "--conversation-spill-persist" in a else "")
        mtp = arg(a, "--mtp")
        ua = ec.get("user_args", [])
        if ec.get("drafting") == "dflash2":
            pack = (ec.get("dflash2") or {}).get("pack", "")
            s["draft"] = (f"DFlash2 `{os.path.basename(pack)}` (--spec {arg(ua, '--spec', '?')}, "
                          f"--draft-conf {arg(ua, '--draft-conf', '?')})")
        else:
            s["draft"] = f"MTP `{os.path.basename(mtp)}`" if mtp else f"lookup (--spec {arg(a, '--spec', '0')})"
        split = ec.get("layer_split")
        if split:
            s["gpus"] += f" (split {split})"
    return s


def q(vals: list[float], p: float):
    if not vals:
        return None
    v = sorted(vals)
    return v[int(round(p * (len(v) - 1)))]


def vram_while_ready(con, model: str, settle_s: float = 30.0):
    """mediana da VRAM em uso por GPU (tabela samples) nos intervalos em que o modelo estava pronto (tabela timeline),
    pulando os primeiros settle_s de cada intervalo. Inclui o que o desktop usa na GPU0."""
    ev = con.execute("select ts, model, state from timeline order by ts").fetchall()
    spans, start = [], None
    for ts, m, state in ev:
        if m == model and state == "ready":
            start = ts
        elif start is not None and state in ("stopping", "stopped", "failed", "ram_kill", "starting"):
            spans.append((start + settle_s, ts)); start = None
    if start is not None:
        spans.append((start + settle_s, float("inf")))
    per = {}
    for a, b in spans[-40:]:          # os 40 intervalos mais recentes bastam
        if b <= a:
            continue
        for g, v in con.execute("select gpu_index, vram_used_mib from samples where ts between ? and ?",
                                (a, min(b, 1e12))).fetchall():
            if v is not None:
                per.setdefault(g, []).append(v)
    per = {g: vals for g, vals in per.items() if vals}
    if not per:
        return None
    return " / ".join(f"{statistics.median(per[g]) / 1024:.1f}".replace(".", ",") for g in sorted(per)) + " GiB"


def production(db: Path, models: list[str]) -> dict:
    out = {m: {} for m in models}
    if not db.exists():
        return out
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    for m in models:
        rows = con.execute(
            "select ts, prompt_tokens, completion_tokens, cache_read_tokens, prefill_tps, decode_tps "
            "from requests where model = ? and status = 'ok' and aux = 0", (m,)).fetchall()
        dec = [r[5] for r in rows if r[5] and (r[2] or 0) >= MIN_DECODE_TOKENS]
        pre = [r[4] for r in rows if r[4] and (r[1] or 0) - (r[3] or 0) >= MIN_PREFILL_TOKENS]
        loads = [r[0] for r in con.execute(
            "select start_s from swaps where to_model = ? and ok = 1 and start_s > 0", (m,)).fetchall()]
        vram = vram_while_ready(con, m)
        d = {"vram": vram, "n": len(rows), "dec50": q(dec, .5), "dec90": q(dec, .9), "pre50": q(pre, .5), "pre90": q(pre, .9),
             "load50": statistics.median(loads) if loads else None, "nloads": len(loads),
             "max_prompt": max((r[1] or 0) for r in rows) if rows else None}
        if rows:
            day = lambda t: dt.datetime.fromtimestamp(t).strftime("%d/%m")
            d["period"] = f"{day(min(r[0] for r in rows))}–{day(max(r[0] for r in rows))}"
        out[m] = d
    con.close()
    return out


def num(v, fmt="{:.0f}") -> str:
    if v is None:
        return "—"
    return fmt.format(v).replace(",", "X").replace(".", ",").replace("X", ".")


def thousands(v) -> str:
    return "—" if v is None else f"{int(round(v)):,}".replace(",", ".")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=os.path.expanduser("~/.local/state/orquestrator/orq.db"))
    ap.add_argument("--out", default=str(REPO / "MODELS.md"))
    a = ap.parse_args()

    cfg = yaml.safe_load((REPO / "orquestrator/config.yaml").read_text())
    bench = yaml.safe_load((REPO / "manifest/bench.yaml").read_text())
    models = list(cfg["models"])
    st = {m: structure(m, cfg["models"][m]) for m in models}
    prod = production(Path(a.db), models)
    b = lambda m, k: ((bench.get(m) or {}).get(k) or {}).get("value") or "—"

    L = ["# Modelos locais", "",
         f"Gerado por `scripts/model_table.py` em {dt.date.today().strftime('%d/%m/%Y')}. Máquina: 2× RTX 3060 12 GB "
         "com teto de 1500 MHz (ver HARDWARE.md). Um modelo na GPU por vez (o orquestrador troca conforme o pedido).", "",
         "## Configuração", "",
         "| Modelo | Engine | GPUs | Contexto | KV | Slots | Cache de conversa | Draft | Visão | Descarga ociosa |",
         "|---|---|---|---|---|---|---|---|---|---|"]
    for m in models:
        s = st[m]
        L.append(f"| {m} | {s['engine']} | {s['gpus']} | {s['ctx']} | {s['kv']} | {s['slots']} | {s['cache']} | "
                 f"{s['draft']} | {s['vision']} | {s['idle']} |")

    L += ["", "## Velocidade (tok/s)", "",
          "| Modelo | Decode curto (bench) | Decode longo (bench) | Prefill (bench) | Produção: decode p50 / p90 | "
          "Produção: prefill p50 / p90 | Pedidos (período) | Carga p50 |",
          "|---|---|---|---|---|---|---|---|"]
    for m in models:
        p = prod[m]
        dec = f"{num(p.get('dec50'))} / {num(p.get('dec90'))}" if p.get("dec50") else "—"
        pre = f"{thousands(p.get('pre50'))} / {thousands(p.get('pre90'))}" if p.get("pre50") else "—"
        n = f"{thousands(p['n'])} ({p['period']})" if p.get("n") else "—"
        load = f"{num(p.get('load50'))} s" if p.get("load50") else b(m, "load")
        L.append(f"| {m} | {b(m, 'decode_short')} | {b(m, 'decode_long')} | {b(m, 'prefill')} | {dec} | {pre} | {n} | {load} |")

    L += ["", "## Memória e extras", "",
          "| Modelo | VRAM produção (GPU0 / GPU1) | VRAM bench | RAM (bench) | Extras |", "|---|---|---|---|---|"]
    for m in models:
        labels = (("troca de conversa no park", "park_swap"), ("KV por posição", "kv_per_position"),
                  ("carga de agente", "decode_agent"))
        extra = "; ".join(f"{t}: {b(m, k)}" for t, k in labels if b(m, k) != "—")
        L.append(f"| {m} | {prod[m].get('vram') or '—'} | {b(m, 'vram')} | {b(m, 'ram')} | {extra or '—'} |")

    L += ["", "## Como ler", "",
          "- **Bench**: medidas anotadas à mão em `manifest/bench.yaml`, cada uma com data e fonte. As de 11/12 saíram de "
          "`scripts/bench.py` e `bench-perf/load.py` pelo orquestrador, com a visão ligada (`bench/2026-12-11.md`). O decode "
          "longo depende do texto: o de 11/12 é um resumo, e o lookup de n-gramas acerta mais quando a resposta repete o prompt.",
          f"- **Produção**: pedidos reais do orquestrador (`orq.db`, tabela `requests`, só métricas). Decode conta pedidos "
          f"com ≥ {MIN_DECODE_TOKENS} tokens gerados; prefill, pedidos com ≥ {thousands(MIN_PREFILL_TOKENS)} tokens novos "
          "fora do cache. Mistura todos os tamanhos de contexto e, nos modelos de 2 slots, pedidos simultâneos, por isso "
          "fica abaixo do bench curto.",
          "- **VRAM (produção)**: mediana do `nvidia-smi` (tabela `samples`) com o modelo pronto, por GPU; a GPU0 inclui "
          "o desktop (é a dos monitores).",
          "- **Carga p50**: tempo do pedido de troca até o modelo responder (`swaps.start_s`), mediana; sem histórico, o "
          "valor anotado no bench.",
          "- **Slots** = `max_inflight` do orquestrador (pedidos atendidos ao mesmo tempo).",
          "- **Cache de conversa**: onde a conversa fica guardada entre pedidos para não reler o prompt. No Inkling é o "
          "IK2_PARK; nos Qwen4, o `--conversation-cache-mib` do Strata (RAM) e as conversas no SSD (`--conversation-spill-dir`, desde 12/12; `bench/2026-12-12-ssd.md`); no NemoChonk, o "
          "MAYA_NC_SLOT_KEEP (RAM) e o MAYA_NC_SLOT_DISK (SSD), que se perdem quando o engine descarrega "
          "(desde 25/12; `bench/2026-12-25-nemochonk-slots.md`).",
          "- **Visão**: o Inkling lê imagens com o `maya-vision` na GPU; os Qwen4, com o `strata-vision` na CPU, residente "
          "(~0,9 GiB de RAM, nada de VRAM; ~1,5 s por imagem de 512×512). Ligar a visão não mudou o decode (A/B de 11/12). "
          "O NemoChonk lê com a torre Pixtral do próprio engine, sob demanda na GPU 0 (0 MiB residente).",
          ""]
    Path(a.out).write_text("\n".join(L), encoding="utf-8")
    print(f"escrito {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
