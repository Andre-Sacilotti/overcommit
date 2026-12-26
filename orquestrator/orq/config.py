"""Configuracao enxuta usada pela ponte MCP (sem depender de FastAPI)."""
from __future__ import annotations

import copy
import os
from pathlib import Path

import yaml

DEFAULTS = {
    "state_dir": "~/.local/state/orquestrator",
    "listen": {"host": "127.0.0.1", "port": 8080},
    "consultants": {
        "chain": ["opus", "deepseek", "local"],
        "timeout_s": 2400,          # 40 min por consulta
        "keep_open_s": 600,         # tempo que a aba fica aberta para follow-up
        "herdr_session": "orq",
        "max_context_bytes": 120_000,
        "max_answer_bytes": 60_000,
        "planners": {
            "opus": {"harness": "claude", "model": "claude-opus-5-5",
                     "effort": "max", "enabled": False},
            "deepseek": {"harness": "opencode",
                         "model": "opencode-go/deepseek-v4.1-flash#max",
                         "steps": 12, "enabled": True},
            "local": {"harness": "local", "model": "Inkling-2-Mini (UD-Q4_K_XL)", "enabled": True},
        },
        "reviewers": {
            "deepseek": {"harness": "opencode",
                         "model": "opencode-go/deepseek-v4.1-flash#max",
                         "steps": 8, "enabled": True},
        },
    },
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_bridge_config(path: str | Path) -> dict:
    path = Path(path).expanduser()
    raw = yaml.safe_load(path.read_text()) or {}
    cfg = _merge(DEFAULTS, raw)
    cfg["config_path"] = str(path.resolve())
    cfg["state_dir"] = os.path.expanduser(str(cfg["state_dir"]))
    listen = cfg.setdefault("listen", {})
    listen.setdefault("host", "127.0.0.1")
    listen.setdefault("port", 8080)
    cons = cfg.setdefault("consultants", {})
    cons.setdefault("chain", ["opus", "deepseek", "local"])
    cons.setdefault("herdr_session", "orq")
    cons.setdefault("timeout_s", 2400)
    cons.setdefault("keep_open_s", 600)
    cons.setdefault("max_context_bytes", 120_000)
    cons.setdefault("max_answer_bytes", 60_000)
    cfg["scheduler_url"] = f"http://{listen['host']}:{listen['port']}"
    return cfg
