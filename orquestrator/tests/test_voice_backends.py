"""Unit tests for the multi-backend PersonaPlexManager (no scheduler process)."""
from __future__ import annotations

import asyncio
import socket
from pathlib import Path

import pytest

from orq.personaplex import (
    PersonaPlexError,
    PersonaPlexManager,
    PersonaPlexUnavailable,
    PersonaPlexUnknownBackend,
)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class DummySched:
    def __init__(self, tmp: Path):
        self.config_dir = tmp
        self.state_dir = tmp / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state = "stopped"
        self.current = None
        self.inflight = {}
        self.waiters = []
        self.events = []

    def emit(self, event, **kw):
        self.events.append((event, kw))

    async def stop_idle_llm(self, reason="personaplex", timeout=180.0):
        self.state = "stopped"
        self.current = None


def make_script(tmp: Path, name: str) -> Path:
    script = tmp / name
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    return script


def test_flat_config_is_a_single_backend(tmp_path):
    sched = DummySched(tmp_path)
    script = make_script(tmp_path, "fake-personaplex.sh")
    cfg = {
        "enabled": True, "host": "127.0.0.1", "port": free_port(),
        "script": str(script), "health_path": "/",
        "pid_file": str(tmp_path / "personaplex.pid"),
        "start_timeout_s": 260, "stop_timeout_s": 120,
    }
    m = PersonaPlexManager(cfg, sched)
    assert m.backend_names() == ["personaplex"]
    assert m.default_backend == "personaplex"
    st = m.snapshot()
    assert st["running"] is False and st["pid"] is None
    assert st["backends"]["personaplex"]["script"] == str(script)
    assert st["backends"]["personaplex"]["health_path"] == "/"


def test_nested_backends_status_and_errors(tmp_path):
    sched = DummySched(tmp_path)
    alpha = make_script(tmp_path, "fake-alpha.sh")
    beta = make_script(tmp_path, "fake-beta.sh")
    cfg = {
        "enabled": True, "host": "127.0.0.1", "port": free_port(),
        "default_backend": "alpha",
        "backends": {
            "alpha": {"script": str(alpha), "pid_file": str(tmp_path / "alpha.pid"),
                      "health_path": "/", "start_timeout_s": 20, "stop_timeout_s": 10},
            "beta": {"script": str(beta), "pid_file": str(tmp_path / "beta.pid"),
                     "health_path": "/health", "mode": "turn-based",
                     "protocol": "http-wav", "language": "pt", "tools": True},
            "nemotron": {"enabled": False, "script": str(tmp_path / "nemotron-run.sh"),
                         "pid_file": str(tmp_path / "nemotron.pid")},
            "missing": {"script": str(tmp_path / "does-not-exist.sh"),
                        "pid_file": str(tmp_path / "missing.pid")},
        },
    }
    m = PersonaPlexManager(cfg, sched)
    assert m.backend_names() == ["alpha", "beta", "nemotron", "missing"]
    st = m.snapshot()
    assert st["backend"] is None and st["default_backend"] == "alpha"
    assert set(st["backends"]) == {"alpha", "beta", "nemotron", "missing"}
    assert st["backends"]["beta"]["mode"] == "turn-based"
    assert st["backends"]["beta"]["tools"] is True
    assert st["backends"]["nemotron"]["enabled"] is False

    with pytest.raises(PersonaPlexUnknownBackend):
        asyncio.run(m.start("nope"))
    with pytest.raises(PersonaPlexUnavailable) as err:
        asyncio.run(m.start("nemotron"))
    assert "desabilitado" in str(err.value)
    with pytest.raises(PersonaPlexUnavailable) as err:
        asyncio.run(m.start("missing"))
    assert "ainda nao instalado" in str(err.value)


def test_disabled_manager(tmp_path):
    sched = DummySched(tmp_path)
    m = PersonaPlexManager({"enabled": False, "backends": {}}, sched)
    assert m.enabled is False
    with pytest.raises(PersonaPlexError):
        asyncio.run(m.start())
    with pytest.raises(PersonaPlexError):
        asyncio.run(m.stop())


def test_status_keeps_legacy_top_level_fields(tmp_path):
    sched = DummySched(tmp_path)
    script = make_script(tmp_path, "fake-alpha.sh")
    port = free_port()
    cfg = {
        "enabled": True, "host": "127.0.0.1", "port": port,
        "default_backend": "alpha",
        "backends": {"alpha": {"script": str(script),
                               "pid_file": str(tmp_path / "alpha.pid")}},
    }
    m = PersonaPlexManager(cfg, sched)
    st = asyncio.run(m.status())
    for key in ("enabled", "running", "pid", "port", "url", "starting", "last_action",
                "last_action_s", "last_error", "health", "llm", "swap",
                "backend", "default_backend", "backend_info", "backends"):
        assert key in st, key
    assert st["port"] == port and st["url"].endswith(f":{port}/")
    assert st["llm"] == {"state": "stopped", "current": None, "inflight": 0, "waiting": 0}
    assert st["swap"] == "exclusive"
    assert st["backend_info"]["name"] == "alpha"
