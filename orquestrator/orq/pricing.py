"""Custo simulado da API na nuvem e custo de eletricidade do uso local (Brasil).

Tudo e estimativa: os tokens vem da telemetria real (tabela `requests`), os precos sao os de lista
abaixo e podem ser trocados no config.yaml (`pricing:`), sem mexer no codigo:

    pricing:
      electricity: {tariff_brl_kwh: 0.95, extra_system_w: 80}
      models:            # se existir, SUBSTITUI a lista padrao
        - {id: x, label: "X", input: 1.0, output: 5.0, cache_read: 0.1}

Precos em US$ por 1 milhao de tokens. `long` (opcional) vale para o pedido inteiro quando o prompt dele passa de
`above_prompt_tokens`.
"""
from __future__ import annotations

import copy
from typing import Any, Iterable

DEFAULT_MODELS: list[dict] = [
    {"id": "opus-5.5", "label": "Claude Opus 5.5",
     "input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 5.00},
    {"id": "sonnet-5.5", "label": "Claude Sonnet 5.5",
     "input": 2.00, "output": 10.00, "cache_read": 0.10, "cache_write": 2.50},
    # Haiku 5.5: 0,10/0,50 ate 100K de prompt e 0,50/2,50 acima. O preco de leitura de cache nao esta
    # publicado onde consultei: 0,1x do input (0,01) e 0,1x do input longo (0,05) sao SUPOSICOES.
    {"id": "haiku-5.5", "label": "Claude Haiku 5.5",
     "input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125,
     "long": {"above_prompt_tokens": 100_000, "input": 0.50, "output": 2.50, "cache_read": 0.05}},
    # GPT 6.1 Terra (tabela curta, fontes de terceiros): a faixa longa so comeca em 272K de prompt e o maior
    # contexto local e 262144, entao nao entra aqui. Escrita de cache (1,25/M por 30 min) nao e cobrada.
    {"id": "gpt-6.1-terra", "label": "GPT 6.1 Terra",
     "input": 1.00, "output": 5.00, "cache_read": 0.05, "cache_write": 1.25},
]

DEFAULT_ELECTRICITY: dict[str, float] = {
    "tariff_brl_kwh": 1.10,    # residencial com impostos (ICMS ~18% + PIS/Cofins ~4,9%) sobre ~R$ 0,85/kWh sem
    "tariff_low_brl_kwh": 0.85,    # impostos; a tarifa real depende da distribuidora/estado/bandeira
    "tariff_high_brl_kwh": 1.30,
    "usd_brl": 5.87,           # cambio FIXO (fechamento de 18/11/2026): nao consulta cotacao; troque aqui se quiser
    "extra_system_w": 100.0,   # CPU Xeon E5-2680 v4 + RAM + placa + SSDs enquanto ha modelo carregado (suposicao)
    "psu_efficiency": 0.90,    # a GPU e medida na placa; a fonte perde ~10% ate a tomada (suposicao)
}

NOTES = [
    "Tokens reais da telemetria local. Preco = lista da API, sem desconto de lote e sem cache escrito.",
    "Entrada nova = prompt que nao veio do cache local; leitura de cache cobrada a taxa de cache.",
    "Opus 5.5 e Sonnet 5.5: tabela oficial. Haiku 5.5: taxa de cache assumida. GPT 6.1 Terra: agregadores.",
    "Escrita de cache: 1,25x o input (5 min) nos Claude; GPT 6.1 Terra 1,25/M (30 min). So aparece na tabela de precos.",
]


def pricing_models(cfg: dict | None) -> list[dict]:
    custom = ((cfg or {}).get("pricing") or {}).get("models")
    return copy.deepcopy(custom if custom else DEFAULT_MODELS)


def electricity_params(cfg: dict | None) -> dict[str, float]:
    out = dict(DEFAULT_ELECTRICITY)
    out.update(((cfg or {}).get("pricing") or {}).get("electricity") or {})
    return out


def _rates(model: dict, prompt: int) -> tuple[float, float, float]:
    long = model.get("long")
    if long and prompt > int(long.get("above_prompt_tokens", 0)):
        return (float(long["input"]), float(long["output"]),
                float(long.get("cache_read", model.get("cache_read", 0.0))))
    return float(model["input"]), float(model["output"]), float(model.get("cache_read", 0.0))


def simulate_costs(rows: Iterable[tuple[Any, ...]], cfg: dict | None = None) -> dict:
    """rows = (modelo_local, prompt_tokens, cache_read_tokens, completion_tokens), um por pedido."""
    models = pricing_models(cfg)
    totals = {m["id"]: {"usd": 0.0, "input_usd": 0.0, "cache_usd": 0.0, "output_usd": 0.0} for m in models}
    by_local: dict[str, dict[str, float]] = {}
    for local, prompt, cache, out in rows:
        prompt = int(prompt or 0)
        cache = min(int(cache or 0), prompt)
        out = int(out or 0)
        new = prompt - cache
        slot = by_local.setdefault(local, {m["id"]: 0.0 for m in models})
        for m in models:
            r_in, r_out, r_cache = _rates(m, prompt)
            c_in, c_cache, c_out = new * r_in / 1e6, cache * r_cache / 1e6, out * r_out / 1e6
            t = totals[m["id"]]
            t["input_usd"] += c_in
            t["cache_usd"] += c_cache
            t["output_usd"] += c_out
            t["usd"] += c_in + c_cache + c_out
            slot[m["id"]] += c_in + c_cache + c_out
    return {
        "models": [{k: v for k, v in m.items()} for m in models],
        "totals": totals,
        "by_local": by_local,
        "notes": NOTES,
    }


def _energy_block(gpu_wh: float, seconds: float, tokens: int, p: dict) -> dict:
    gpu_kwh = max(0.0, gpu_wh) / 1000.0
    extra_kwh = float(p["extra_system_w"]) * max(0.0, seconds) / 3600.0 / 1000.0
    eff = min(1.0, max(0.5, float(p["psu_efficiency"])))
    wall_kwh = (gpu_kwh + extra_kwh) / eff
    mid = wall_kwh * float(p["tariff_brl_kwh"])
    usd_brl = float(p["usd_brl"]) or 1.0
    return {
        "gpu_kwh": gpu_kwh, "extra_kwh": extra_kwh, "wall_kwh": wall_kwh, "seconds": seconds,
        "avg_gpu_w": (gpu_wh * 3600.0 / seconds) if seconds > 0 else None,
        "brl": mid,
        "brl_low": wall_kwh * float(p["tariff_low_brl_kwh"]),
        "brl_high": wall_kwh * float(p["tariff_high_brl_kwh"]),
        "usd": mid / usd_brl,
        "usd_low": wall_kwh * float(p["tariff_low_brl_kwh"]) / usd_brl,
        "usd_high": wall_kwh * float(p["tariff_high_brl_kwh"]) / usd_brl,
        "brl_per_mtok": (mid / (tokens / 1e6)) if tokens else None,
        "usd_per_mtok": (mid / usd_brl / (tokens / 1e6)) if tokens else None,
    }


def electricity(energy: dict, tokens: int, cfg: dict | None = None) -> dict:
    """Eletricidade do uso local, na tomada. GPU = potencia medida (nvidia-smi); resto do sistema = suposicao.

    `active`: so enquanto havia pedido na GPU (o que se atribui aos tokens processados).
    `loaded`: enquanto havia modelo carregado (inclui GPU ociosa e a carga do modelo); teto do que o uso local
    pode ter custado. Testes feitos fora do orquestrador, com ele parado, nao entram.
    """
    p = electricity_params(cfg)
    return {
        "active": _energy_block(energy.get("wh_active", 0.0), energy.get("active_s", 0.0), tokens, p),
        "loaded": _energy_block(energy.get("wh_loaded", 0.0), energy.get("loaded_s", 0.0), tokens, p),
        "params": p,
        "tariff_usd_kwh": float(p["tariff_brl_kwh"]) / (float(p["usd_brl"]) or 1.0),
        "assumed": ["extra_system_w", "psu_efficiency", "tariff_brl_kwh"],
    }


def local_prices(phase: dict, cfg: dict | None = None) -> dict:
    """Tabela de precos do local, no formato das tabelas dos modelos anunciados (US$ por 1M tokens).

    Preco = eletricidade (GPU medida na fase + resto do sistema estimado, na tomada, na tarifa) / tokens da fase:
      input       = energia do prefill / tokens novos do prompt (os que nao vieram do cache)
      output      = energia do decode / tokens gerados
      cache read  = 0: ler o KV ja guardado nao recalcula nada; o custo da atencao sobre o contexto longo ja esta
                    dentro do input e do output
      cache write = input: o prefill ja grava o KV, sem sobretaxa (a nuvem cobra 1,25x o input por isso)
    """
    p = electricity_params(cfg)
    eff = min(1.0, max(0.5, float(p["psu_efficiency"])))
    usd_per_kwh = float(p["tariff_brl_kwh"]) / (float(p["usd_brl"]) or 1.0)

    def usd(wh: float, sec: float) -> float:
        kwh = (wh / 1000.0 + float(p["extra_system_w"]) * sec / 3600.0 / 1000.0) / eff
        return kwh * usd_per_kwh

    rows = []
    for model, x in sorted((phase.get("models") or {}).items()):
        inp = usd(x["wh_pre"], x["s_pre"]) / x["new_tokens"] * 1e6 if x["new_tokens"] else None
        out = usd(x["wh_dec"], x["s_dec"]) / x["out_tokens"] * 1e6 if x["out_tokens"] else None
        rows.append({
            "model": model, "n": x["n"],
            "input": inp, "output": out, "cache_read": 0.0, "cache_write": inp,
            "prefill_tps": x["new_tokens"] / x["s_pre"] if x["s_pre"] > 0 else None,
            "decode_tps": x["out_tokens"] / x["s_dec"] if x["s_dec"] > 0 else None,
            "gpu_w_decode": x["wh_dec"] * 3600.0 / x["s_dec"] if x["s_dec"] > 0 else None,
        })
    return {"rows": rows, "since": phase.get("since"), "skipped": phase.get("skipped", 0),
            "usd_per_kwh": usd_per_kwh}


def capacity(models: dict, days: int = 30) -> dict:
    """Projecao simples: se o modelo rodou N minutos e processou X de input novo, Y de cache e Z de output, em um mes de
    `days` dias de 24 h (rodando o tempo todo) ele faz  tokens x (days x 24 x 60 / N).  Para N = 15 min e 30 dias o
    multiplicador e 2880.  Os tokens e os minutos sao os da janela escolhida no dashboard, direto do historico.
    `models` = o campo `models` do summary (tokens por modelo e `busy_s`, o tempo que ele rodou pedidos)."""
    month_min = days * 24 * 60
    rows = []
    for name, m in sorted((models or {}).items()):
        busy_min = (m.get("busy_s") or 0.0) / 60.0
        if busy_min < 1.0:                      # menos de 1 min rodado: o multiplicador viraria milhoes (conta sem sentido)
            continue
        obs = {"input": m.get("cache_new_tokens") or 0, "cache": m.get("cache_read_tokens") or 0,
               "output": m.get("completion_tokens") or 0}
        mult = month_min / busy_min
        month = {k: v * mult for k, v in obs.items()}
        month["total"] = sum(month.values())
        rows.append({"model": name, "n": m.get("requests") or 0, "busy_min": busy_min, "observed": obs,
                     "multiplier": mult, "month": month, "day": {k: v / days for k, v in month.items()}})
    return {"rows": rows, "days": days, "month_minutes": month_min}


def max_capacity(rows: list[dict], peaks: dict, days: int = 30) -> dict:
    """Maximo por tipo de token em `days` dias de 24 h, a GPU so fazendo aquilo, no ritmo que o modelo ja mostrou:
      output = decode tok/s x segundos      (a GPU so gerando)
      input  = prefill tok/s x segundos     (a GPU so processando prompt novo)
      cache  = cache lido por segundo ocupado nos turnos quase so de cache x segundos (o que o seu uso entrega; cache nao
               custa GPU, entao nao e um teto fisico)
    `pico` usa o p95 por pedido em vez da media sustentada. Os tres sao alternativas, nao somam.
    `rows` = local_prices()["rows"] (decode_tps/prefill_tps sustentados); `peaks` = Store.peak_rates()."""
    secs = float(days) * 86400.0

    def mul(v):
        return v * secs if v else None
    out = []
    for r in rows:
        pk = peaks.get(r["model"]) or {}
        out.append({
            "model": r["model"], "n": r["n"],
            "decode_tps": r.get("decode_tps"), "prefill_tps": r.get("prefill_tps"), "cache_tps": pk.get("cache_tps"),
            "decode_p95": pk.get("decode_p95"), "prefill_p95": pk.get("prefill_p95"),
            "month": {"output": mul(r.get("decode_tps")), "input": mul(r.get("prefill_tps")), "cache": mul(pk.get("cache_tps"))},
            "peak": {"output": mul(pk.get("decode_p95")), "input": mul(pk.get("prefill_p95"))},
        })
    return {"rows": out, "days": days, "seconds": secs}
