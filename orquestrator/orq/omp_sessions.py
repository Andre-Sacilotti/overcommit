"""Leitura somente leitura das sessoes do omp (stats.db + JSONL).

O dashboard nunca escreve no omp. O acesso ao SQLite e `mode=ro` e o JSONL e
limitado ao diretorio de sessoes.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

DEFAULT_STATS = "~/.omp/stats.db"
DEFAULT_SESSIONS = "~/.omp/agent/sessions"


def _expand(value: str | None, default: str) -> Path:
    return Path(value or default).expanduser()


def _connect(stats_db: Path) -> sqlite3.Connection | None:
    if not stats_db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{stats_db}?mode=ro", uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error:
        return None


def _title(path: Path) -> str | None:
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for _ in range(8):
                line = f.readline()
                if not line:
                    break
                try:
                    d = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if d.get("type") == "session" and d.get("title"):
                    return str(d["title"])
                if d.get("type") == "title" and d.get("title"):
                    return str(d["title"])
    except OSError:
        pass
    return None


def list_sessions(limit: int = 50, stats_db: str | None = None,
                  sessions_dir: str | None = None) -> list[dict[str, Any]]:
    stats = _expand(stats_db, DEFAULT_STATS)
    root = _expand(sessions_dir, DEFAULT_SESSIONS)
    con = _connect(stats)
    if con is None:
        return []
    try:
        rows = con.execute(
            """SELECT session_file, requests, started_at, ended_at, total_tokens,
                      cost_total, models, tool_calls
               FROM session_rollup
               ORDER BY COALESCE(ended_at, started_at) DESC LIMIT ?""",
            (max(1, min(limit, 500)),)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    out = []
    for r in rows:
        raw = Path(str(r["session_file"] or "")).expanduser()
        path = raw
        try:
            rel = raw.resolve().relative_to(root.resolve())
            sid = str(rel)
        except (ValueError, OSError):
            sid = raw.name
        started = r["started_at"]
        ended = r["ended_at"]
        duration_s = round((ended - started) / 1000.0, 1) if started and ended else None
        out.append({
            "id": sid,
            "path": str(path),
            "title": _title(path) or path.stem,
            "folder": path.parent.name,
            "requests": r["requests"],
            "started_at": started,
            "ended_at": ended,
            "duration_s": duration_s,
            "total_tokens": r["total_tokens"],
            "cost_total": r["cost_total"],
            "models": r["models"],
            "tool_calls": r["tool_calls"],
            "size": path.stat().st_size if path.exists() else None,
        })
    return out


def _flatten_message(entry: dict) -> dict | None:
    m = entry.get("message") or {}
    role = m.get("role")
    if role not in ("user", "assistant", "system"):
        return None
    content = m.get("content")
    text, thinking, tools = [], [], []
    if isinstance(content, str):
        text.append(content)
    elif isinstance(content, list):
        for p in content:
            if not isinstance(p, dict):
                continue
            pt = p.get("type")
            if pt == "text":
                if p.get("text"):
                    text.append(str(p["text"]))
            elif pt == "thinking":
                if p.get("thinking"):
                    thinking.append(str(p["thinking"]))
            elif pt in ("toolCall", "tool_call", "tool"):
                # so o nome da ferramenta: argumentos e intencao sao conteudo da conversa
                tools.append({"name": p.get("name") or p.get("toolName") or "tool"})
    body = "\n".join(text).strip()
    think = "\n".join(thinking).strip()
    if not body and not think and not tools and role != "user":
        return None
    # Somente metadados: o dashboard nunca mostra o texto nem o raciocinio da conversa, so o tamanho.
    return {
        "type": "message",
        "role": role,
        "model": m.get("model"),
        "provider": m.get("provider"),
        "ts": entry.get("timestamp") or m.get("timestamp"),
        "text_chars": len(body),
        "thinking_chars": len(think),
        "tools": tools,
        "usage": m.get("usage") or {},
    }


def session_detail(path: str, sessions_dir: str | None = None,
                   max_messages: int = 600, max_bytes: int = 5_000_000) -> dict[str, Any]:
    root = _expand(sessions_dir, DEFAULT_SESSIONS).resolve()
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = root / p
    p = p.resolve()
    try:
        p.relative_to(root)
    except ValueError as e:
        raise ValueError("sessao fora do diretorio permitido") from e
    if not p.is_file():
        raise FileNotFoundError(str(p))

    meta: dict[str, Any] = {}
    try:
        with p.open(encoding="utf-8", errors="replace") as f:
            for _ in range(8):
                line = f.readline()
                if not line:
                    break
                try:
                    d = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if d.get("type") == "session":
                    meta = d
                    break
    except OSError:
        pass

    size = p.stat().st_size
    start = max(0, size - max(1, max_bytes))
    with p.open("rb") as f:
        f.seek(start)
        data = f.read().decode("utf-8", "replace")
    lines = data.splitlines()
    if start > 0 and lines:
        lines = lines[1:]

    messages = []
    for line in lines:
        try:
            d = json.loads(line)
        except (ValueError, TypeError):
            continue
        t = d.get("type")
        if t == "message":
            msg = _flatten_message(d)
            if msg:
                messages.append(msg)
        elif t == "model_change" and d.get("model"):
            messages.append({"type": "model_change", "ts": d.get("timestamp"),
                             "model": d.get("model")})
        elif t == "custom_message" and d.get("content"):
            messages.append({"type": "custom", "ts": d.get("timestamp"),
                             "subtype": d.get("customType"),
                             "text_chars": len(str(d.get("content")))})
    return {
        "path": str(p),
        "id": str(p.relative_to(root)) if p.is_relative_to(root) else p.name,
        "title": _title(p) or meta.get("title") or p.stem,
        "meta": {k: meta.get(k) for k in ("id", "cwd", "timestamp", "title", "version")},
        "messages": messages[-max(1, max_messages):],
        "truncated": start > 0,
        "size": size,
    }
