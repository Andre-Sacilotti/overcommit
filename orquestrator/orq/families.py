"""Arquiteturas (familias de pesos) dos modelos locais, para o filtro do dashboard.

O padrao abaixo agrupa os ids do orquestrador pela arquitetura do modelo. Troque ou acrescente no config.yaml:

    pricing:
      families:
        - {id: qwen-3.8-coder, label: "Qwen 3.8 Coder", models: ["Qwen3.8-Flash-Next-GSQ-RCO-Coder (IQ1_M)"]}

Ids que nao estao em nenhum grupo aparecem sozinhos (com o proprio id como rotulo).
"""
from __future__ import annotations

DEFAULT_FAMILIES: list[dict] = [
    {"id": "qwen-3.8-coder", "label": "Qwen3.8-Flash-Next-GSQ-RCO-Coder", "models": ["Qwen3.8-Flash-Next-GSQ-RCO-Coder (IQ1_M)"]},
    {"id": "glm-5.3-flash", "label": "GLM-5.3-Flash-Coder-RCO-152E", "models": ["GLM-5.3-Flash-Coder-RCO-152E (IQ2_XXS)"]},
    {"id": "ling-3.2-air", "label": "Ling-3.2-air", "models": ["Ling-3.2-air (Maya-S-IQ2_XXS)"]},
    {"id": "inkling-2-mini", "label": "Inkling-2-Mini", "models": ["Inkling-2-Mini (UD-Q4_K_XL)"]},
    {"id": "qwen4-35b-a3b", "label": "Qwen4-35B-A3B", "models": ["Qwen4-35B-A3B (UD-Q4_K_XL 262K int8)", "Qwen4-35B-A3B (UD-Q2_K_XL 262K int8)", "Qwen4-35B-A3B (UD-Q2_K_XL 262K int8 1 slot)", "Qwen4-35B-A3B-abliterated (UD-Q2_K_XL 262K int8)", "Qwen4-35B-A3B-Cyber (Q4_K_M 262K int8)", "Swift-Qwen4-35B-A3B (Q4_K_M 262K int8)", "Swift-Qwen4-35B-A3B (Q4_K_XL 262K int8)"]},
]


def family_list(cfg: dict | None, seen_models: list[str]) -> list[dict]:
    """Familias que tem algum modelo com historico, na ordem acima; modelos sem grupo entram sozinhos."""
    custom = ((cfg or {}).get("pricing") or {}).get("families")
    groups = [dict(g) for g in (custom or DEFAULT_FAMILIES)]
    seen = set(seen_models)
    out, used = [], set()
    for g in groups:
        present = [m for m in g.get("models", []) if m in seen]
        used.update(g.get("models", []))
        if present:
            out.append({"id": g["id"], "label": g["label"], "models": present})
    for m in sorted(seen - used):
        out.append({"id": m, "label": m, "models": [m]})
    return out
