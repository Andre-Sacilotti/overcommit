"""Testes do agendador com backends falsos (sem GPU). Rodar: python3 -m pytest -q tests/"""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
FAKE = Path(__file__).resolve().parent / "fake_backend.py"
FAKE_PLEX = Path(__file__).resolve().parent / "fake_personaplex.py"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Env:
    def __init__(self, tmp: Path, policy: dict | None = None, boot_delay=0.3, stop_delay=0.0,
                 extra_cmd: dict[str, list[str]] | None = None, personaplex: bool = False,
                 voice_backends: list[str] | None = None, memory_guard: dict | None = None,
                 model_extra: dict[str, dict] | None = None, extra_cfg: dict | None = None,
                 extra_env: dict[str, str] | None = None):
        self.tmp = tmp
        self.act = tmp / "activity.log"
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.plex_port = free_port()
        self.plex_log = tmp / "personaplex.log"
        self.plex_logs: dict[str, Path] = {}
        self.plex_env: dict[str, str] = {}
        spec = {  # id: (tier, max_inflight)
            "orchestrator": ("root", 1), "coder": ("worker", 1),
            "researcher": ("worker", 3), "planner": ("worker", 1)}
        models = {}
        for mid, (tier, cap) in spec.items():
            p = free_port()
            cmd = [sys.executable, str(FAKE), "--port", "{port}", "--name", "{name}", "--log", str(self.act),
                   "--boot-delay", str(boot_delay), "--stop-delay", str(stop_delay)]
            cmd += list((extra_cmd or {}).get(mid) or [])
            models[mid] = {
                "tier": tier, "max_inflight": cap, "port": p, "served_name": f"srv-{mid}",
                "cmd": cmd,
                "ready_timeout_s": 20, "stop_timeout_s": 10, **((model_extra or {}).get(mid) or {})}
        pol = {"idle_grace_s": 1.5, "max_hold_s": 30, "min_dwell_s": 0, "max_queue": 64, "sse_keepalive_s": 0.5}
        pol.update(policy or {})
        cfg = {"listen": {"host": "127.0.0.1", "port": self.port}, "state_dir": str(tmp / "state"),
               "gpu": {"check": False}, "policy": pol, "models": models,
               # a guarda le a RAM de verdade; nos testes so liga quando o teste passa um meminfo falso
               "memory_guard": memory_guard or {"enabled": False}}
        if voice_backends:
            backends = {}
            for name in voice_backends:
                script = tmp / f"fake-{name}"
                shutil.copy(FAKE_PLEX, script)
                script.chmod(0o755)
                # All voice backends share the same 8998-style port (one at a time).
                port = self.plex_port
                pid = tmp / f"{name}.pid"
                log = tmp / f"{name}.log"
                self.plex_logs[name] = log
                up = name.upper()
                self.plex_env.update({
                    f"FAKE_PLEX_PORT_{up}": str(port),
                    f"FAKE_PLEX_PID_{up}": str(pid),
                    f"FAKE_PLEX_LOG_{up}": str(log),
                })
                backends[name] = {
                    "enabled": True, "script": str(script), "health_path": "/",
                    "pid_file": str(pid), "start_timeout_s": 20, "stop_timeout_s": 10,
                }
            cfg["personaplex"] = {
                "enabled": True, "host": "127.0.0.1", "port": self.plex_port,
                "default_backend": voice_backends[0], "backends": backends,
            }
        elif personaplex:
            script = tmp / "fake-personaplex"
            shutil.copy(FAKE_PLEX, script)
            script.chmod(0o755)
            cfg["personaplex"] = {
                "enabled": True, "script": str(script), "host": "127.0.0.1",
                "port": self.plex_port, "pid_file": str(tmp / "personaplex.pid"),
                "start_timeout_s": 20, "stop_timeout_s": 10,
            }
            self.plex_logs["personaplex"] = self.plex_log
            self.plex_env = {
                "FAKE_PLEX_PORT": str(self.plex_port),
                "FAKE_PLEX_PID": str(tmp / "personaplex.pid"),
                "FAKE_PLEX_LOG": str(self.plex_log),
            }
        cfg.update(extra_cfg or {})
        self.plex_env = {**self.plex_env, **(extra_env or {})}
        (tmp / "config.yaml").write_text(yaml.safe_dump(cfg))
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "scheduler.py"), "--config", str(tmp / "config.yaml")],
            stdout=open(tmp / "scheduler.out", "w"), stderr=subprocess.STDOUT,
            env={**os.environ, **self.plex_env})
        for _ in range(100):
            try:
                if httpx.get(self.base + "/health", timeout=1).status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.1)
        raise RuntimeError("agendador nao subiu:\n" + (tmp / "scheduler.out").read_text())

    def chat(self, model, work=0.05, stream=False, aux=False, **extra):
        """Pedido de verdade (com `tools`, como o do omp) ou, com aux=True, auxiliar (sem tools, max_tokens pequeno)."""
        body = {"model": model, "messages": [{"role": "user", "content": "oi"}], "stream": stream,
                "x_work_s": work, **extra}
        if aux:
            body["max_tokens"] = 1024
        else:
            body.setdefault("tools", [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}])
        return httpx.post(self.base + "/v1/chat/completions", json=body, timeout=60)

    def status(self):
        return httpx.get(self.base + "/status", timeout=5).json()

    def plex_start(self, backend=None):
        if backend:
            return httpx.post(self.base + "/admin/personaplex/start",
                              params={"backend": backend}, timeout=30)
        return httpx.post(self.base + "/admin/personaplex/start", timeout=30)

    def voice_start(self, backend=None):
        """Alias novo: JSON body em vez de query."""
        body = {"backend": backend} if backend else {}
        return httpx.post(self.base + "/admin/voice/start", json=body, timeout=30)

    def plex_stop(self):
        return httpx.post(self.base + "/admin/personaplex/stop", timeout=30)

    def plex_status(self):
        return httpx.get(self.base + "/admin/personaplex/status", timeout=5).json()

    def plex_actions(self, backend=None):
        logs = [self.plex_logs[backend]] if backend else list(self.plex_logs.values())
        out = []
        for path in logs:
            if path.exists():
                out += [line.split()[0] for line in path.read_text().splitlines()]
        return out

    def intervals(self):
        """[(nome, pid, inicio, fim)] a partir do log de START/STOP dos backends falsos."""
        starts, out = {}, []
        if not self.act.exists():
            return out
        for line in self.act.read_text().splitlines():
            kind, name, pid, ts = line.split()
            if kind == "START":
                starts[pid] = (name, float(ts))
            else:
                n, t0 = starts.pop(pid)
                out.append((n, pid, t0, float(ts)))
        out += [(n, pid, t0, float("inf")) for pid, (n, t0) in starts.items()]
        return sorted(out, key=lambda x: x[2])

    def order(self):
        return [n.removeprefix("srv-") for n, *_ in self.intervals()]

    def assert_exclusive(self):
        iv = self.intervals()
        for (n1, _, s1, e1), (n2, _, s2, e2) in zip(iv, iv[1:]):
            assert e1 <= s2, f"{n1} ainda vivo quando {n2} comecou ({e1 - s2:+.2f}s)"

    def close(self):
        self.proc.send_signal(signal.SIGINT)
        try:
            self.proc.wait(20)
        except subprocess.TimeoutExpired:
            self.proc.kill()


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.close()


def test_basic_roundtrip_and_model_rewrite(env):
    r = env.chat("orchestrator")
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "srv-orchestrator"
    assert env.status()["current"] == "orchestrator"
    r = env.chat("coder")
    assert r.json()["choices"][0]["message"]["content"] == "srv-coder"
    assert env.chat("nao-existe").status_code == 404
    ids = [m["id"] for m in httpx.get(env.base + "/v1/models").json()["data"]]
    assert sorted(ids) == ["coder", "orchestrator", "planner", "researcher"]


def test_never_two_backends_and_expected_order(env):
    env.chat("orchestrator")
    env.chat("coder", work=0.3)
    env.chat("orchestrator")
    with_threads = [threading.Thread(target=env.chat, args=("researcher",), kwargs={"work": 0.6}) for _ in range(3)]
    [t.start() for t in with_threads]
    [t.join() for t in with_threads]
    env.chat("orchestrator")
    time.sleep(0.5)
    assert env.order() == ["orchestrator", "coder", "orchestrator", "researcher", "orchestrator"]
    env.assert_exclusive()


def test_researcher_parallel_on_one_backend(env):
    t0 = time.time()
    ts = [threading.Thread(target=env.chat, args=("researcher",), kwargs={"work": 1.0}) for _ in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert env.order().count("researcher") == 1
    assert time.time() - t0 < 2.8  # 3 x 1 s em paralelo + carga, nao em serie


def test_coder_is_serial(env):
    ts = [threading.Thread(target=env.chat, args=("coder",), kwargs={"work": 0.6}) for _ in range(2)]
    t0 = time.time()
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert time.time() - t0 >= 1.2
    assert env.order() == ["coder"]


def test_root_takes_over_without_waiting_for_grace(env):
    env.chat("coder")                       # coder ocioso e no ar
    t0 = time.time()
    env.chat("orchestrator")                # root: nao espera idle_grace_s (1,5 s)
    dt = time.time() - t0
    assert dt < 1.4, dt
    assert env.order() == ["coder", "orchestrator"]


def test_worker_to_worker_waits_for_grace(env):
    env.chat("coder")
    t0 = time.time()
    env.chat("researcher")                  # worker pedindo a vez de worker ocioso: espera o grace
    assert time.time() - t0 >= 1.4
    assert env.order() == ["coder", "researcher"]


def test_worker_is_sticky_between_turns(env):
    env.chat("coder")
    done = {}

    def other():
        done["r"] = env.chat("researcher")
        done["t"] = time.time()

    th = threading.Thread(target=other)
    th.start()
    # o coder volta a pedir dentro do grace (entre turnos): continua no ar, sem troca
    for _ in range(3):
        time.sleep(0.8)
        env.chat("coder")
    assert env.order() == ["coder"], "o coder foi trocado no meio da tarefa"
    th.join()
    assert env.order() == ["coder", "researcher"]
    env.assert_exclusive()


def test_max_hold_forces_switch_even_with_busy_worker(tmp_path):
    e = Env(tmp_path, policy={"idle_grace_s": 100, "max_hold_s": 2.0})
    try:
        e.chat("coder")
        th = threading.Thread(target=e.chat, args=("researcher",))
        th.start()
        t_end = time.time() + 6
        while th.is_alive() and time.time() < t_end:   # coder sempre ocupado: so max_hold libera
            e.chat("coder", work=0.2)
        th.join(3)
        assert "researcher" in e.order()
        e.assert_exclusive()
    finally:
        e.close()


def test_sse_keepalive_while_swapping(tmp_path):
    e = Env(tmp_path, boot_delay=2.5)
    try:
        body = {"model": "coder", "stream": True, "messages": [], "x_work_s": 0.2}
        comments, data = 0, 0
        with httpx.stream("POST", e.base + "/v1/chat/completions", json=body, timeout=30) as r:
            assert r.status_code == 200
            for line in r.iter_lines():
                if line.startswith(":"):
                    assert data == 0, "comentario depois dos dados"
                    comments += 1
                elif line.startswith("data:"):
                    data += 1
        assert comments >= 2 and data >= 2
    finally:
        e.close()


def test_upstream_status_is_forwarded_when_model_is_warm(env):
    env.chat("coder")
    r = env.chat("coder", stream=True, x_fail=True)
    assert r.status_code == 400


def test_dead_backend_is_recreated(env):
    env.chat("coder")
    pid = int(env.act.read_text().split()[2])
    os.kill(pid, signal.SIGKILL)
    time.sleep(0.5)
    r = env.chat("coder")
    assert r.status_code == 200
    assert env.order() == ["coder", "coder"]


def test_queue_full_returns_503(tmp_path):
    e = Env(tmp_path, policy={"max_queue": 2}, boot_delay=1.5)
    try:
        ts = [threading.Thread(target=e.chat, args=("coder",)) for _ in range(2)]
        [t.start() for t in ts]
        time.sleep(0.3)
        r = e.chat("coder")
        assert r.status_code == 503 and r.headers.get("retry-after")
        [t.join() for t in ts]
    finally:
        e.close()


def test_client_disconnect_during_swap_does_not_leak_slot(tmp_path):
    e = Env(tmp_path, boot_delay=1.5)
    try:
        body = {"model": "coder", "stream": True, "messages": [], "x_work_s": 5}
        with httpx.stream("POST", e.base + "/v1/chat/completions", json=body, timeout=30) as r:
            next(r.iter_lines())     # primeiro comentario: ainda trocando
        time.sleep(2.5)              # carrega e termina de limpar
        st = e.status()
        assert st["inflight"] == {} and st["waiting"] == []
        assert e.chat("coder").status_code == 200
    finally:
        e.close()


def test_backend_stopped_when_scheduler_exits(tmp_path):
    e = Env(tmp_path)
    e.chat("coder")
    e.close()
    time.sleep(0.5)
    assert all(end != float("inf") for *_, end in e.intervals())


def test_aux_and_worker_requests_together_do_not_loop(env):
    """Regressao do omp: ao chamar um subagente ele manda juntos o pedido do coder e um pedido auxiliar do
    orquestrador (sem tools). O agendador subia/descia o orquestrador em laco, sem nunca atender ninguem."""
    env.chat("orchestrator")
    res = {}

    def go(name, **kw):
        res[name] = env.chat(**kw)

    ts = [threading.Thread(target=go, args=("aux",), kwargs=dict(model="orchestrator", aux=True, work=0.3)),
          threading.Thread(target=go, args=("coder",), kwargs=dict(model="coder", work=0.3))]
    ts[0].start()
    # deixa o auxiliar de root entrar em voo antes do coder; sem isso a corrida pode
    # deixar o auxiliar deferido (comportamento intencional) e o teste vira flaky.
    for _ in range(100):
        if env.status()["inflight"].get("orchestrator"):
            break
        time.sleep(0.02)
    ts[1].start()
    [t.join(30) for t in ts]
    assert res["aux"].status_code == 200 and res["coder"].status_code == 200
    assert env.order() == ["orchestrator", "coder"], env.order()
    env.assert_exclusive()


def test_aux_request_does_not_steal_the_gpu_from_a_worker(env):
    env.chat("coder")
    done = {}
    th = threading.Thread(target=lambda: done.update(r=env.chat("orchestrator", aux=True)))
    th.start()
    time.sleep(3.0)                               # bem alem de idle_grace_s (1,5 s)
    assert th.is_alive() and env.order() == ["coder"], "o auxiliar tirou a GPU do coder"
    real = env.chat("orchestrator")               # um pedido de verdade troca; o auxiliar e atendido junto
    th.join(15)
    assert not th.is_alive() and done["r"].status_code == 200 and real.status_code == 200
    assert env.order() == ["coder", "orchestrator"]


def test_aux_alone_starts_the_root(env):
    assert env.chat("orchestrator", aux=True).status_code == 200
    assert env.order() == ["orchestrator"]


def test_aux_times_out_instead_of_hanging_forever(tmp_path):
    e = Env(tmp_path, policy={"aux_timeout_s": 2.0})
    try:
        e.chat("coder")
        t0 = time.time()
        r = e.chat("orchestrator", aux=True)
        assert r.status_code == 503 and 1.5 < time.time() - t0 < 6
        assert e.order() == ["coder"]
    finally:
        e.close()


def test_root_serves_its_own_queue_before_leaving(env):
    """Root no ar com pedidos proprios na fila e um worker esperando: atende os seus, depois cede."""
    env.chat("orchestrator")
    res = {}
    ts = [threading.Thread(target=lambda i=i: res.update({i: env.chat("orchestrator", work=0.4)})) for i in range(3)]
    tc = threading.Thread(target=lambda: res.update(c=env.chat("coder")))
    [t.start() for t in ts]
    time.sleep(0.1)
    tc.start()
    [t.join(30) for t in ts + [tc]]
    assert all(r.status_code == 200 for r in res.values()) and len(res) == 4
    assert env.order() == ["orchestrator", "coder"], env.order()


def test_telemetry_api(env):
    r = env.chat("orchestrator")
    assert r.status_code == 200

    live = httpx.get(env.base + "/api/live", timeout=5).json()
    assert live["status"]["current"] == "orchestrator"
    assert any(x["model"] == "orchestrator" for x in live["requests"])
    assert live["timeline"]
    assert live["events"]
    assert "cache" in live and "latest" in live["cache"]

    summary = httpx.get(env.base + "/api/summary?window=1h", timeout=5).json()
    assert summary["totals"]["requests"] >= 1
    assert summary["models"]["orchestrator"]["requests"] >= 1
    assert "orchestrator" in summary["residence"]
    assert "cache_hit_rate" in summary["totals"]
    assert summary["models"]["orchestrator"]["cache_hit_rate"] == 0

    cache = httpx.get(env.base + "/api/cache", timeout=5)
    assert cache.status_code == 200 and "samples" in cache.json()

    logs = httpx.get(env.base + "/api/logs?source=events&lines=5", timeout=5).json()
    assert logs["source"] == "events" and logs["lines"]
    assert httpx.get(env.base + "/api/logs?source=../../etc/passwd", timeout=5).status_code == 404


def test_telemetry_sse(env):
    env.chat("orchestrator")
    seen_snapshot = False
    with httpx.stream("GET", env.base + "/api/stream", timeout=10) as r:
        assert r.status_code == 200
        for line in r.iter_lines():
            if line.startswith("event: snapshot"):
                seen_snapshot = True
            elif line.startswith("data:") and seen_snapshot:
                assert "orchestrator" in line
                break
    assert seen_snapshot


def test_consultant_toggle_api(env):
    base = env.base + "/api/consultants/planner/opus"
    r = httpx.post(base + "/enable", timeout=5)
    assert r.status_code == 200 and r.json()["enabled"] is True
    r = httpx.post(base + "/disable", timeout=5)
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert httpx.post(env.base + "/api/consultants/nope/opus/enable",
                      timeout=5).status_code == 400


def test_local_planner_disabled_returns_503(env):
    assert env.chat("planner").status_code == 200
    assert httpx.post(env.base + "/api/consultants/planner/local/disable",
                      timeout=5).status_code == 200
    r = env.chat("planner")
    assert r.status_code == 503
    assert "desligado" in r.json()["error"]["message"]
    assert httpx.post(env.base + "/api/consultants/planner/local/enable",
                      timeout=5).status_code == 200
    assert env.chat("planner").status_code == 200


def test_dashboard_html(env):
    r = httpx.get(env.base + "/dashboard", timeout=5)
    assert r.status_code == 200 and "orquestrator" in r.text
    assert 'data-tab="chat"' not in r.text
    assert 'id="tab-chat"' in r.text and 'style="display:none"' in r.text
    assert 'data-tab="params"' in r.text and 'id="tab-params"' in r.text
    assert "profiles/coder.json" in r.text and "--max-context" in r.text
    css = httpx.get(env.base + "/dashboard/app.css", timeout=5)
    assert css.status_code == 200
    assert ".param-source" in css.text and ".param-step" in css.text
    js = httpx.get(env.base + "/dashboard/app.js", timeout=5)
    assert js.status_code == 200 and "/v1/chat/completions" in js.text
    assert "/api/model-params" in js.text
    for marker in ("data-ctx-step", "paramCtxSource", "paramModelLimits", "profile_changed"):
        assert marker in js.text
    assert httpx.get(env.base + "/", timeout=5, follow_redirects=True).status_code == 200


def test_admin_post_rejects_foreign_origin(env):
    r = httpx.post(env.base + "/admin/stop", headers={"Origin": "http://evil.invalid"},
                   timeout=5)
    assert r.status_code == 403
    assert env.status()["state"] != "stopping"


def test_sessions_api(env):
    r = httpx.get(env.base + "/api/sessions", timeout=5)
    assert r.status_code == 200 and "sessions" in r.json()
    r = httpx.get(env.base + "/api/session?path=/etc/passwd", timeout=5)
    assert r.status_code == 400


def test_chat_api_crud_and_messages(env):
    base = env.base + "/api/chats"
    r = httpx.post(base, json={"model": "orchestrator"}, timeout=5)
    assert r.status_code == 201
    chat = r.json()["chat"]
    cid = chat["id"]
    assert chat["title"] == "Novo chat" and chat["model"] == "orchestrator"
    assert chat["message_count"] == 0

    listed = httpx.get(base, timeout=5).json()["chats"]
    assert any(c["id"] == cid for c in listed)

    r = httpx.get(f"{base}/{cid}", timeout=5)
    assert r.status_code == 200 and r.json()["messages"] == []

    r = httpx.post(f"{base}/{cid}/messages",
                   json={"role": "user", "content": "Como configuro o coder3d?",
                         "model": "orchestrator"}, timeout=5)
    assert r.status_code == 201
    body = r.json()
    assert body["message"]["role"] == "user"
    assert body["chat"]["title"] == "Como configuro o coder3d?"
    assert body["chat"]["message_count"] == 1

    r = httpx.post(f"{base}/{cid}/messages", json={
        "role": "assistant", "content": "Use task com agent glb3d",
        "model": "orchestrator", "reasoning": "pensei no agente",
        "tool_calls": ["task"], "tokens": {"completion_tokens": 12}}, timeout=5)
    assert r.status_code == 201
    detail = httpx.get(f"{base}/{cid}", timeout=5).json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
    assistant = detail["messages"][1]
    assert assistant["tool_calls"] == ["task"]
    assert assistant["tokens"]["completion_tokens"] == 12
    assert assistant["reasoning"] == "pensei no agente"

    r = httpx.patch(f"{base}/{cid}", json={"title": "Coder 3D", "model": "coder"}, timeout=5)
    assert r.status_code == 200
    assert r.json()["chat"]["title"] == "Coder 3D"
    assert r.json()["chat"]["model"] == "coder"

    # o chat com atividade mais recente fica primeiro
    cid2 = httpx.post(base, json={}, timeout=5).json()["chat"]["id"]
    assert httpx.get(base, timeout=5).json()["chats"][0]["id"] == cid2
    httpx.post(f"{base}/{cid}/messages",
               json={"role": "system", "content": "nota"}, timeout=5)
    assert httpx.get(base, timeout=5).json()["chats"][0]["id"] == cid

    assert httpx.get(f"{base}/naoexiste", timeout=5).status_code == 404
    assert httpx.post(f"{base}/naoexiste/messages", json={"role": "user", "content": "x"},
                      timeout=5).status_code == 404
    assert httpx.patch(f"{base}/naoexiste", json={"title": "x"}, timeout=5).status_code == 404
    assert httpx.delete(f"{base}/naoexiste", timeout=5).status_code == 404
    assert httpx.post(f"{base}/{cid}/messages", json={"role": "tool", "content": "x"},
                      timeout=5).status_code == 400
    assert httpx.post(f"{base}/{cid}/messages", json={"role": "user", "content": 123},
                      timeout=5).status_code == 400
    assert httpx.patch(f"{base}/{cid}", json={"title": ""}, timeout=5).status_code == 400
    assert httpx.patch(f"{base}/{cid}", json={}, timeout=5).status_code == 400

    assert httpx.delete(f"{base}/{cid}", timeout=5).status_code == 200
    assert httpx.get(f"{base}/{cid}", timeout=5).status_code == 404
    assert all(c["id"] != cid for c in httpx.get(base, timeout=5).json()["chats"])


def test_chat_api_rejects_foreign_origin(env):
    cid = httpx.post(env.base + "/api/chats", json={"model": "orchestrator"},
                     timeout=5).json()["chat"]["id"]
    headers = {"Origin": "http://evil.invalid"}
    assert httpx.post(env.base + "/api/chats", json={}, headers=headers,
                      timeout=5).status_code == 403
    assert httpx.patch(f"{env.base}/api/chats/{cid}", json={"title": "x"},
                       headers=headers, timeout=5).status_code == 403
    assert httpx.post(f"{env.base}/api/chats/{cid}/messages",
                      json={"role": "user", "content": "x"}, headers=headers,
                      timeout=5).status_code == 403
    assert httpx.delete(f"{env.base}/api/chats/{cid}", headers=headers,
                        timeout=5).status_code == 403
    chat = httpx.get(f"{env.base}/api/chats/{cid}", timeout=5).json()["chat"]
    assert chat["title"] == "Novo chat" and chat["message_count"] == 0


def test_model_params_api_apply_reset_and_no_reload(tmp_path):
    """API de -ts/-ctk/-ctv/-c: valida, faz backup, aplica no proximo load e reseta."""
    from orq.model_params import create_baseline, default_baseline_path

    e = Env(tmp_path, extra_cmd={"coder": [
        "-ts", "9,12", "-ctk", "q4_0", "-ctv", "q4_0", "-c", "8192"]})
    cfg_path = tmp_path / "config.yaml"
    baseline_path = default_baseline_path(cfg_path)
    try:
        create_baseline(cfg_path, baseline_path)
        baseline_bytes = baseline_path.read_bytes()

        view = httpx.get(e.base + "/api/model-params", timeout=5).json()
        coder = view["models"]["coder"]
        assert coder["values"] == {"split": "9,12", "ctk": "q4_0", "ctv": "q4_0", "ctx": 8192}
        assert all(coder["supports"].values())
        assert view["models"]["orchestrator"]["supports"]["ctx"] is False
        assert view["baseline"]["exists"] is True

        original = cfg_path.read_text()
        r = httpx.put(e.base + "/api/model-params",
                      json={"models": {"coder": {"ctx": 100}}}, timeout=5)
        assert r.status_code == 400
        assert cfg_path.read_text() == original
        assert not list(tmp_path.glob("config.yaml.bak-modelparams-2*"))

        r = httpx.put(e.base + "/api/model-params",
                      json={"models": {"coder": {"ctx": 9000}}},
                      headers={"Origin": "http://evil.invalid"}, timeout=5)
        assert r.status_code == 403

        assert e.chat("coder").status_code == 200
        view = httpx.get(e.base + "/api/model-params", timeout=5).json()
        assert view["models"]["coder"]["loaded"] is True
        assert view["models"]["coder"]["pending_fields"] == []

        r = httpx.put(e.base + "/api/model-params", json={"models": {"coder": {
            "split": "10,12", "ctk": "q8_0", "ctv": "q8_0", "ctx": 9000}}}, timeout=5)
        assert r.status_code == 200, r.text
        applied = r.json()
        assert applied["applies_next_load"] == ["coder"]
        assert "proximo load" in applied["note"]
        assert Path(applied["backup"]).exists()
        data = yaml.safe_load(cfg_path.read_text())
        coder_cmd = data["models"]["coder"]["cmd"]
        assert coder_cmd[coder_cmd.index("-c") + 1] == "9000"
        assert coder_cmd[coder_cmd.index("-ts") + 1] == "10,12"

        view = httpx.get(e.base + "/api/model-params", timeout=5).json()
        coder = view["models"]["coder"]
        assert coder["values"]["ctx"] == 9000
        assert coder["running"]["ctx"] == 8192          # backend no ar nao foi recarregado
        assert set(coder["pending_fields"]) == {"split", "ctk", "ctv", "ctx"}
        assert coder["applies_next_load"] is True

        # um request no backend atual continua funcionando e nao houve segundo load
        assert e.chat("coder").status_code == 200
        assert e.order().count("coder") == 1

        r = httpx.post(e.base + "/api/model-params/reset", json={}, timeout=5)
        assert r.status_code == 200, r.text
        reset = r.json()
        assert reset["changed"]["coder"]["ctx"] == 8192
        assert "continua no ar" in reset["note"]
        assert baseline_path.read_bytes() == baseline_bytes
        data = yaml.safe_load(cfg_path.read_text())
        coder_cmd = data["models"]["coder"]["cmd"]
        assert coder_cmd[coder_cmd.index("-c") + 1] == "8192"
        assert coder_cmd[coder_cmd.index("-ts") + 1] == "9,12"

        view = httpx.get(e.base + "/api/model-params", timeout=5).json()
        coder = view["models"]["coder"]
        assert coder["pending_fields"] == []
        assert coder["differs_from_baseline"] == []

        # reset de novo: idempotente
        r = httpx.post(e.base + "/api/model-params/reset", json={}, timeout=5)
        assert r.status_code == 200 and r.json()["changed"] == {}

        # POST alias + corpo de um modelo so
        r = httpx.post(e.base + "/api/model-params",
                       json={"model": "coder", "ctx": 9000}, timeout=5)
        assert r.status_code == 200 and r.json()["changed"]["coder"]["ctx"] == 9000
        r = httpx.post(e.base + "/api/model-params/reset", json={}, timeout=5)
        assert r.status_code == 200 and r.json()["changed"]["coder"]["ctx"] == 8192
    finally:
        e.close()


def test_model_params_api_coder_profile_ctx(tmp_path):
    """Ctx do coder/Strata: le/grava --max-context no profile, sem `-c` no config."""
    import json

    from orq.model_params import create_baseline, default_baseline_path

    profile = tmp_path / "profiles" / "coder.json"
    profile.parent.mkdir()
    profile.write_text(json.dumps({
        "exe": "component:strata-engine",
        "args": ["--pack", "/packs/coder", "--max-context", "131072",
                 "--kv", "int8", "--kv-resident", "32768"],
        "model_name": "qwen3.8-flash-next-coder-iq1_m",
        "gpu": [0, 1],
    }, indent=2) + "\n")
    e = Env(tmp_path, extra_cmd={"coder": ["--profile", str(profile)]})
    cfg_path = tmp_path / "config.yaml"
    baseline_path = default_baseline_path(cfg_path)
    try:
        create_baseline(cfg_path, baseline_path)
        baseline_bytes = baseline_path.read_bytes()

        view = httpx.get(e.base + "/api/model-params", timeout=5).json()
        coder = view["models"]["coder"]
        assert coder["supports"] == {"split": False, "ctk": False, "ctv": False, "ctx": True}
        assert coder["values"]["ctx"] == 131072
        assert coder["ctx_source"]["kind"] == "profile"
        assert coder["ctx_source"]["display_path"].endswith("profiles/coder.json")
        assert coder["limits"]["ctx_max"] == 262144
        assert coder["limits"]["ctx_recommended"] == 131072
        assert coder["baseline"] == {"ctx": 131072}
        assert view["baseline"]["profiles"]["coder"]["sha256"]
        assert view["models"]["orchestrator"]["supports"]["ctx"] is False

        cfg_before = cfg_path.read_text()
        assert e.chat("coder").status_code == 200
        assert httpx.get(e.base + "/api/model-params",
                         timeout=5).json()["models"]["coder"]["loaded"] is True

        r = httpx.put(e.base + "/api/model-params",
                      json={"models": {"coder": {"ctx": 139264}}}, timeout=5)
        assert r.status_code == 200, r.text
        applied = r.json()
        assert applied["applies_next_load"] == ["coder"]
        assert applied["changed"]["coder"]["ctx"] == 139264
        assert applied["profile_changed"]["coder"]["ctx"] == 139264
        assert Path(applied["backup"]).name.startswith("coder.json.bak-modelparams-")
        assert cfg_path.read_text() == cfg_before       # nem sinal de `-c` no YAML
        assert json.loads(profile.read_text())["args"][
            json.loads(profile.read_text())["args"].index("--max-context") + 1] == "139264"

        view = httpx.get(e.base + "/api/model-params", timeout=5).json()
        coder = view["models"]["coder"]
        assert coder["values"]["ctx"] == 139264
        assert coder["running"]["ctx"] == 131072       # backend no ar nao foi recarregado
        assert coder["pending_fields"] == ["ctx"]
        assert coder["differs_from_baseline"] == ["ctx"]
        assert e.chat("coder").status_code == 200
        assert e.order().count("coder") == 1

        r = httpx.post(e.base + "/api/model-params/reset", json={}, timeout=5)
        assert r.status_code == 200, r.text
        reset = r.json()
        assert reset["changed"]["coder"]["ctx"] == 131072
        assert "continua no ar" in reset["note"]
        assert Path(reset["backup"]).name.startswith("coder.json.bak-modelparams-")
        assert baseline_path.read_bytes() == baseline_bytes
        assert json.loads(profile.read_text())["args"][
            json.loads(profile.read_text())["args"].index("--max-context") + 1] == "131072"
        coder = httpx.get(e.base + "/api/model-params", timeout=5).json()["models"]["coder"]
        assert coder["pending_fields"] == [] and coder["differs_from_baseline"] == []

        # limite do modelo/engine: 262144 aceito, acima recusado
        assert httpx.put(e.base + "/api/model-params",
                         json={"models": {"coder": {"ctx": 262144}}},
                         timeout=5).status_code == 200
        r = httpx.put(e.base + "/api/model-params",
                      json={"models": {"coder": {"ctx": 262145}}}, timeout=5)
        assert r.status_code == 400 and "fora da faixa" in r.json()["error"]["message"]
    finally:
        e.close()


# ---------------------------------------------------------------- PersonaPlex
def _wait_for(fn, timeout=10.0, interval=0.05):
    end = time.time() + timeout
    while time.time() < end:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condicao nao ocorreu")


def test_personaplex_start_then_text_swap(tmp_path):
    """Voz sobe sob demanda e o primeiro texto derruba a voz antes de carregar o LLM."""
    e = Env(tmp_path, personaplex=True)
    try:
        st = e.status()
        assert st["personaplex"]["enabled"] is True
        assert st["personaplex"]["running"] is False and st["voice"]["mode"] == "text"

        r = e.plex_start()
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["running"] is True and body["health"] == 200
        assert e.plex_status()["health"] == 200
        st = e.status()
        assert st["voice"]["mode"] == "personaplex" and st["personaplex"]["running"]
        assert e.order() == []                      # o LLM nao carregou para subir a voz

        r = e.chat("orchestrator")
        assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "srv-orchestrator"
        st = _wait_for(lambda: (lambda s: s if not s["personaplex"]["running"] else None)(e.status()))
        assert st["current"] == "orchestrator" and st["voice"]["mode"] == "text"
        assert e.plex_actions() == ["START", "STOP"]
        assert e.order() == ["orchestrator"]
        # o script falso nunca chamou /admin/stop|load: so START/STOP foram registrados
        assert all("admin" not in line for line in e.plex_log.read_text().splitlines())
    finally:
        e.close()


def test_personaplex_start_stops_idle_llm_and_stop_leaves_it_stopped(tmp_path):
    e = Env(tmp_path, personaplex=True)
    try:
        assert e.chat("orchestrator").status_code == 200
        r = e.plex_start()
        assert r.status_code == 200, r.text
        st = e.status()
        assert st["state"] == "stopped" and st["current"] is None
        assert st["personaplex"]["running"] is True
        assert e.order() == ["orchestrator"]        # a voz nao subiu com o LLM no ar

        r = e.plex_stop()
        assert r.status_code == 200 and r.json()["running"] is False
        st = e.status()
        assert st["state"] == "stopped" and st["current"] is None
        # stop nao recarrega o LLM: o proximo texto e que carrega
        assert e.order() == ["orchestrator"]
        assert e.chat("orchestrator").status_code == 200
        assert e.order() == ["orchestrator", "orchestrator"]
        assert e.plex_actions() == ["START", "STOP"]
    finally:
        e.close()


def test_personaplex_start_is_idempotent(tmp_path):
    e = Env(tmp_path, personaplex=True)
    try:
        assert e.plex_start().status_code == 200
        r = e.plex_start()
        assert r.status_code == 200 and r.json()["running"] is True
        assert e.plex_actions() == ["START"]
    finally:
        e.close()


def test_personaplex_start_409_with_llm_request_in_flight(tmp_path):
    e = Env(tmp_path, personaplex=True)
    try:
        done = {}
        th = threading.Thread(target=lambda: done.update(r=e.chat("coder", work=3)))
        th.start()
        _wait_for(lambda: e.status()["inflight"].get("coder"))
        r = e.plex_start()
        assert r.status_code == 409 and "voo" in r.json()["error"]["message"]
        th.join(20)
        assert done["r"].status_code == 200
        assert e.plex_actions() == []               # nao tentou subir a voz
        assert e.status()["current"] == "coder"
    finally:
        e.close()


def test_personaplex_script_flags_manual_path_preserved():
    """O script real aceita --no-llm/--scheduler e mantem usage/status sem GPU."""
    script = ROOT / "tools" / "personaplex-run.sh"
    help_out = subprocess.run([str(script), "--help"], capture_output=True, text=True, timeout=10)
    assert help_out.returncode == 0
    assert "--no-llm" in help_out.stdout and "--scheduler" in help_out.stdout
    assert "start|stop|restart|status|logs" in help_out.stdout
    st = subprocess.run([str(script), "status", "--scheduler"], capture_output=True, text=True, timeout=30)
    assert st.returncode == 0 and "modo: --no-llm" in st.stdout


def test_voice_backend_registry_switch_and_status(tmp_path):
    """Dois backends fake na mesma porta: start A, start B para A e sobe B."""
    e = Env(tmp_path, voice_backends=["alpha", "beta"])
    try:
        st = e.status()
        assert st["personaplex"]["default_backend"] == "alpha"
        assert st["personaplex"]["backend"] is None
        assert set(st["personaplex"]["backends"]) == {"alpha", "beta"}
        assert st["voice"]["backend"] is None and st["voice"]["mode"] == "text"

        r = e.plex_start("alpha")
        assert r.status_code == 200, r.text
        st = e.status()
        assert st["personaplex"]["backend"] == "alpha"
        assert st["personaplex"]["running"] and st["voice"]["active"]
        assert st["voice"]["backend"] == "alpha"
        assert st["personaplex"]["backends"]["alpha"]["running"] is True
        assert st["personaplex"]["backends"]["beta"]["running"] is False
        assert st["personaplex"]["backend_info"]["mode"] == "full-duplex"

        r = e.plex_start("beta")
        assert r.status_code == 200, r.text
        st = e.status()
        assert st["personaplex"]["backend"] == "beta"
        assert st["personaplex"]["backends"]["alpha"]["running"] is False
        assert e.plex_actions("alpha") == ["START", "STOP"]
        assert e.plex_actions("beta") == ["START"]
        # nunca dois backends escutando ao mesmo tempo
        assert not (st["personaplex"]["backends"]["alpha"]["running"]
                    and st["personaplex"]["backends"]["beta"]["running"])

        r = e.plex_stop()
        assert r.status_code == 200 and r.json()["running"] is False
        assert e.plex_actions("beta") == ["START", "STOP"]
    finally:
        e.close()


def test_voice_backend_text_swap_stops_active_backend(tmp_path):
    e = Env(tmp_path, voice_backends=["alpha", "beta"])
    try:
        assert e.plex_start("beta").status_code == 200
        r = e.chat("orchestrator")
        assert r.status_code == 200
        st = _wait_for(lambda: (lambda s: s if not s["personaplex"]["running"] else None)(e.status()))
        assert st["current"] == "orchestrator"
        assert st["personaplex"]["backend"] is None
        assert st["voice"]["mode"] == "text"
        assert e.plex_actions("beta") == ["START", "STOP"]
    finally:
        e.close()


def test_voice_backend_unknown_and_alias(tmp_path):
    e = Env(tmp_path, voice_backends=["alpha", "beta"])
    try:
        r = e.plex_start("nope")
        assert r.status_code == 400
        assert "desconhecido" in r.json()["error"]["message"]
        assert e.plex_actions() == []

        # alias novo aceita {"backend": "..."} no JSON
        r = e.voice_start("beta")
        assert r.status_code == 200, r.text
        assert r.json()["backend"] == "beta"
        assert r.json()["default_backend"] == "alpha"
        assert httpx.get(e.base + "/admin/voice/status", timeout=5).json()["backend"] == "beta"
    finally:
        e.close()


def test_voice_status_keeps_legacy_fields(tmp_path):
    e = Env(tmp_path, voice_backends=["alpha", "beta"])
    try:
        st = e.plex_status()
        for key in ("enabled", "running", "pid", "port", "url", "starting", "last_action",
                    "last_action_s", "last_error", "health", "llm", "swap",
                    "backend", "default_backend", "backend_info", "backends"):
            assert key in st, key
        assert st["swap"] == "exclusive"
        assert st["llm"]["state"] == "stopped"
        assert st["backends"]["alpha"]["script"].endswith("fake-alpha")
        assert st["backends"]["beta"]["pid_file"].endswith("beta.pid")
    finally:
        e.close()


# ---------------------------------------------------------------- guarda de memoria (20/11/2026)
from scheduler import MemGuard, lowram_cmd, parse_meminfo, parse_psi, wrap_oom  # noqa: E402

MG = {"warn_gib": 5, "critical_gib": 2.5, "critical_for_s": 3, "psi_full_avg10": 10}


def _meminfo(avail_gib: float) -> str:
    return (f"MemTotal:       32000000 kB\nMemFree:          500000 kB\n"
            f"MemAvailable:   {int(avail_gib * 1024 * 1024)} kB\nHugePages_Total:       0\n")


def test_parse_meminfo_and_psi():
    mi = parse_meminfo(_meminfo(3))
    assert mi["MemAvailable"] == 3 * 1024 ** 3 and mi["HugePages_Total"] == 0
    psi = parse_psi("some avg10=1.50 avg60=0.20 avg300=0.00 total=12\n"
                    "full avg10=12.00 avg60=3.00 avg300=0.10 total=9\n")
    assert psi["full"]["avg10"] == 12.0 and psi["some"]["total"] == 12


def test_memguard_levels_need_time_to_be_critical():
    g = MemGuard(MG)
    assert g.observe(0, 20) == "ok"
    assert g.observe(1, 4) == "warn"
    assert g.observe(2, 2) == "warn"          # abaixo do critico, mas ha menos de 3 s
    assert g.observe(4, 2.4) == "warn"
    assert g.observe(5, 2.3) == "critical"
    assert g.observe(6, 8) == "ok"            # recuperou: zera o relogio
    assert g.observe(7, 2) == "warn"
    # PSI alto so conta com RAM abaixo do aviso
    g2 = MemGuard(MG)
    assert g2.observe(0, 4, psi_full_avg10=30) == "warn"
    assert g2.observe(3, 4, psi_full_avg10=30) == "critical"
    g3 = MemGuard(MG)
    assert g3.observe(0, 12, psi_full_avg10=30) == "ok"
    assert g3.observe(9, 12, psi_full_avg10=30) == "ok"


def test_lowram_cmd_and_oom_wrapper():
    cmd = ["strata", "serve", "--profile", "/p/coder.json", "--port", "1"]
    assert lowram_cmd(cmd, "/p/coder-lowram.json") == ["strata", "serve", "--profile", "/p/coder-lowram.json",
                                                       "--port", "1"]
    assert lowram_cmd(["llama", "serve"], "/x.json") is None
    out = subprocess.run(wrap_oom(["sh", "-c", "cat /proc/self/oom_score_adj"], 900),
                         capture_output=True, text=True).stdout.strip()
    assert out == "900"
    assert wrap_oom(["a"], None) == ["a"]


def _events(e: "Env") -> list[dict]:
    import json
    path = e.tmp / "state" / "events.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _wait(cond, timeout=15.0, step=0.1):
    t_end = time.time() + timeout
    while time.time() < t_end:
        if cond():
            return True
        time.sleep(step)
    return False


def test_memory_guard_never_unloads_on_low_ram(tmp_path):
    """RAM critica so avisa (29/11/2026): descarregar o modelo perdia o cache das conversas."""
    mem = tmp_path / "meminfo"
    mem.write_text(_meminfo(20))
    (tmp_path / "psi").write_text("some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
                                  "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
    e = Env(tmp_path, extra_cmd={"coder": ["--profile", str(tmp_path / "coder.json")]},
            model_extra={"coder": {"ram_guard": True, "profile_lowram": "coder-lowram.json"}},
            memory_guard={"enabled": True, "interval_s": 0.2, "critical_for_s": 0.4, "warn_every_s": 0,
                          "lowram_below_gib": 16, "meminfo_path": str(mem), "psi_path": str(tmp_path / "psi")})
    try:
        assert e.chat("coder").status_code == 200
        st = e.status()["memory"]
        assert st["loaded_profile"] == "normal" and st["level"] == "ok" and st["available_gib"] == 20
        pid = int(e.act.read_text().split()[2])
        assert Path(f"/proc/{pid}/oom_score_adj").read_text().strip() != "900"

        # pedido em voo quando a RAM cai abaixo do critico: termina normal, o modelo continua no ar
        got: dict = {}

        def long_stream():
            body = {"model": "coder", "stream": True, "messages": [], "x_work_s": 3,
                    "tools": [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]}
            with httpx.stream("POST", e.base + "/v1/chat/completions", json=body, timeout=60) as r:
                got["status"] = r.status_code
                got["text"] = "".join(r.iter_text())

        th = threading.Thread(target=long_stream)
        th.start()
        time.sleep(0.5)
        mem.write_text(_meminfo(1.0))
        th.join(30)
        assert got.get("status") == 200 and "error" not in got.get("text", ""), got
        assert _wait(lambda: e.status()["memory"]["level"] == "critical")
        time.sleep(1.0)   # bem alem de critical_for_s
        st = e.status()
        assert st["state"] == "ready" and st["current"] == "coder"
        assert st["memory"]["last_ram_kill"] is None
        evs = [ev["event"] for ev in _events(e)]
        assert "mem_warn" in evs and "ram_kill" not in evs and "backend_died" not in evs

        # o modelo continua servindo, sem recarregar nem trocar de perfil
        assert e.chat("coder").status_code == 200
        log = (tmp_path / "state" / "logs" / "coder.log").read_text()
        assert len([line for line in log.splitlines() if line.startswith("===== ")]) == 1
        e.assert_exclusive()
    finally:
        e.close()


def test_memory_guard_never_kills_unguarded_models(tmp_path):
    mem = tmp_path / "meminfo"
    mem.write_text(_meminfo(1))
    e = Env(tmp_path, memory_guard={"enabled": True, "interval_s": 0.2, "critical_for_s": 0.4,
                                    "warn_every_s": 0, "meminfo_path": str(mem),
                                    "psi_path": str(tmp_path / "nao-existe")})
    try:
        assert e.chat("orchestrator").status_code == 200
        time.sleep(1.5)
        assert e.status()["current"] == "orchestrator" and e.status()["memory"]["level"] == "critical"
        evs = [ev["event"] for ev in _events(e)]
        assert "mem_warn" in evs and "ram_kill" not in evs
    finally:
        e.close()


def test_lowram_profile_when_ram_is_already_low_at_load(tmp_path):
    mem = tmp_path / "meminfo"
    mem.write_text(_meminfo(10))   # acima do critico, abaixo de lowram_below_gib
    e = Env(tmp_path, extra_cmd={"coder": ["--profile", "normal.json"]},
            model_extra={"coder": {"ram_guard": True, "profile_lowram": str(tmp_path / "low.json")}},
            memory_guard={"enabled": True, "interval_s": 0.2, "lowram_below_gib": 16,
                          "meminfo_path": str(mem), "psi_path": str(tmp_path / "nao-existe")})
    try:
        assert e.chat("coder").status_code == 200
        assert e.status()["memory"]["loaded_profile"] == "lowram"
        assert not any(ev["event"] == "ram_kill" for ev in _events(e))
    finally:
        e.close()


def test_engine_child_killed_by_earlyoom_is_detected(tmp_path):
    """O earlyoom mata so o motor (filho); o agendador derruba o resto e o proximo load vai no perfil leve."""
    mem = tmp_path / "meminfo"
    mem.write_text(_meminfo(20))
    e = Env(tmp_path, extra_cmd={"coder": ["--child", "--profile", "normal.json"]},
            model_extra={"coder": {"ram_guard": True, "profile_lowram": str(tmp_path / "low.json")}},
            memory_guard={"enabled": True, "interval_s": 0.2, "engine_min_gib": 0,
                          "meminfo_path": str(mem), "psi_path": str(tmp_path / "nao-existe")})
    try:
        assert e.chat("coder").status_code == 200
        pid = int(e.act.read_text().split()[2])
        assert _wait(lambda: bool(psutil_children(pid)))
        time.sleep(0.6)   # a guarda registra o motor
        os.kill(psutil_children(pid)[0], signal.SIGKILL)
        assert _wait(lambda: any(ev["event"] == "engine_lost" for ev in _events(e)))
        assert _wait(lambda: e.status()["state"] == "stopped")
        assert e.chat("coder").status_code == 200
        assert e.status()["memory"]["loaded_profile"] == "lowram"
    finally:
        e.close()


def psutil_children(pid: int) -> list[int]:
    import psutil
    try:
        return [c.pid for c in psutil.Process(pid).children(recursive=True) if c.status() != psutil.STATUS_ZOMBIE]
    except psutil.Error:
        return []


# ---------------------------------------------------------------- pre-leitura (20/11/2026)
from scheduler import model_files, prefetch_files  # noqa: E402


def test_model_files_and_prefetch_budget(tmp_path):
    a, b = tmp_path / "m.gguf", tmp_path / "mmproj.gguf"
    a.write_bytes(b"x" * (3 << 20))
    b.write_bytes(b"y" * (1 << 20))
    cmd = ["llama", "-m", str(a), "--mmproj", str(b), "-c", "4096", "relativo.gguf", str(a)]
    assert model_files(cmd) == [a, b]
    assert prefetch_files([a, b], threads=3, chunk=1 << 19) == 4 << 20
    assert prefetch_files([a, b], threads=2, chunk=1 << 19, budget=(3 << 20) + (1 << 19)) == (3 << 20) + (1 << 19)
    stop = threading.Event()
    stop.set()
    assert prefetch_files([a, b], stop=stop) == 0


def test_prefetch_on_load_and_prewarm_of_the_root(tmp_path):
    gg = tmp_path / "orch.gguf"
    gg.write_bytes(b"o" * (2 << 20))
    gp = tmp_path / "plan.gguf"
    gp.write_bytes(b"p" * (2 << 20))
    mem = tmp_path / "meminfo"
    mem.write_text(_meminfo(20))
    e = Env(tmp_path, extra_cmd={"orchestrator": ["--model-file", str(gg)], "planner": ["--model-file", str(gp)]},
            model_extra={"orchestrator": {"prefetch": True}, "planner": {"prefetch": True}},
            memory_guard={"enabled": True, "interval_s": 0.5, "meminfo_path": str(mem),
                          "psi_path": str(tmp_path / "nao-existe")})
    try:
        assert e.chat("planner").status_code == 200
        ready = [ev for ev in _events(e) if ev["event"] == "ready"]
        assert ready[-1]["model"] == "planner" and ready[-1]["prefetch_gib"] is not None
        # com o worker no ar, o root (provavel proximo) vai para o cache
        assert _wait(lambda: any(ev["event"] == "prewarm" for ev in _events(e)), timeout=10)
        pw = [ev for ev in _events(e) if ev["event"] == "prewarm"][-1]
        assert pw["model"] == "orchestrator" and pw["during"] == "planner"
        assert e.status()["prewarm"]["model"] == "orchestrator"
        # root no ar -> prewarm do ultimo worker (planner)
        assert e.chat("orchestrator").status_code == 200
        assert _wait(lambda: [ev for ev in _events(e) if ev["event"] == "prewarm"][-1]["model"] == "planner",
                     timeout=10)
    finally:
        e.close()


def test_prefetch_paths_for_non_gguf_model_and_no_coder_prewarm(tmp_path):
    """Coder (strata): pre-le o experts.bin indicado no load; nunca e pre-aquecido (prewarm: false) e,
    com ele no ar (ram_guard), nada e pre-aquecido."""
    exp = tmp_path / "experts.bin"
    exp.write_bytes(b"e" * (2 << 20))
    mem = tmp_path / "meminfo"
    mem.write_text(_meminfo(20))
    e = Env(tmp_path, model_extra={"coder": {"prefetch": True, "prefetch_paths": [str(exp)], "prewarm": False,
                                             "ram_guard": True}},
            memory_guard={"enabled": True, "interval_s": 0.5, "meminfo_path": str(mem),
                          "psi_path": str(tmp_path / "nao-existe")})
    try:
        assert e.chat("coder").status_code == 200
        ready = [ev for ev in _events(e) if ev["event"] == "ready"][-1]
        assert ready["model"] == "coder" and ready["prefetch_gib"] is not None
        assert e.chat("orchestrator").status_code == 200
        time.sleep(3)
        assert not any(ev["event"] == "prewarm" for ev in _events(e))
    finally:
        e.close()


# ---------------------------------------------------------------- reserva da GPU (jobs de assets)
def _lease(e: "Env", **body):
    return httpx.post(e.base + "/admin/gpu/lease", json=body, timeout=30)


def _release(e: "Env", lease_id: str, reload: bool = True):
    return httpx.post(e.base + "/admin/gpu/release", json={"lease_id": lease_id, "reload": reload}, timeout=10)


def test_gpu_lease_unloads_queues_and_reloads(env):
    """Reserva: o LLM ocioso sai, um pedido que chega durante ela espera (sem 503) e, ao soltar, ele volta."""
    assert env.chat("coder").status_code == 200
    r = _lease(env, holder="assets")
    assert r.status_code == 200, r.text
    lease = r.json()
    assert lease["unloaded"] == "coder"
    st = env.status()
    assert st["current"] is None and st["state"] == "stopped"
    assert st["gpu_lease"]["held"] and st["gpu_lease"]["holder"] == "assets"
    res = {}
    t = threading.Thread(target=lambda: res.update(r=env.chat("coder")))
    t.start()
    time.sleep(1.5)
    assert t.is_alive(), "o pedido nao pode ser atendido durante a reserva"
    assert len(env.status()["waiting"]) == 1
    assert env.order() == ["coder"]
    assert _release(env, lease["lease_id"]).json()["reload"] == "coder"
    t.join(20)
    assert res["r"].status_code == 200
    assert env.order() == ["coder", "coder"]
    assert env.status()["gpu_lease"] is None
    env.assert_exclusive()


def test_gpu_lease_waits_for_inflight_request(env):
    assert env.chat("coder").status_code == 200
    res = {}
    t = threading.Thread(target=lambda: res.update(r=env.chat("coder", work=1.5)))
    t.start()
    time.sleep(0.4)
    t0 = time.time()
    r = _lease(env)
    assert r.status_code == 200
    assert time.time() - t0 >= 0.8, "a reserva so vale depois do pedido em voo acabar"
    t.join(10)
    assert res["r"].status_code == 200
    assert env.status()["current"] is None
    _release(env, r.json()["lease_id"], reload=False)


def test_gpu_lease_release_reloads_without_a_request(env):
    assert env.chat("coder").status_code == 200
    lease = _lease(env).json()
    assert _release(env, lease["lease_id"]).status_code == 200
    assert _wait(lambda: env.status()["state"] == "ready" and env.status()["current"] == "coder")
    assert env.order() == ["coder", "coder"]


def test_gpu_lease_without_reload_and_with_nothing_loaded(env):
    lease = _lease(env).json()
    assert lease["unloaded"] is None
    assert _release(env, lease["lease_id"]).json()["reload"] is None
    time.sleep(1.0)
    assert env.status()["current"] is None and env.order() == []
    assert env.chat("orchestrator").status_code == 200   # (a fila volta a andar)


def test_gpu_lease_expires(env):
    assert env.chat("coder").status_code == 200
    _lease(env, max_s=1)
    assert _wait(lambda: env.status()["gpu_lease"] is None, timeout=10)
    assert _wait(lambda: env.status()["current"] == "coder")
    assert any(ev["event"] == "gpu_lease_expired" for ev in _events(env))


def test_gpu_lease_one_at_a_time_and_bad_ids(env):
    lease = _lease(env, holder="a").json()
    r = _lease(env, holder="b", wait_s=0.5)
    assert r.status_code == 409
    assert _release(env, "nao-existe").status_code == 404
    assert _release(env, lease["lease_id"]).status_code == 200
    assert _release(env, lease["lease_id"]).status_code == 404
    r = httpx.post(env.base + "/admin/gpu/lease", headers={"Origin": "http://evil.invalid"}, timeout=5)
    assert r.status_code == 403


def test_gpu_lease_times_out_while_a_request_runs(env):
    """Pedido em voo mais longo que wait_s: 409 e nada fica preso (o LLM continua e a fila anda)."""
    assert env.chat("coder").status_code == 200
    res = {}
    t = threading.Thread(target=lambda: res.update(r=env.chat("coder", work=2.0)))
    t.start()
    time.sleep(0.3)
    assert _lease(env, wait_s=0.5).status_code == 409
    assert env.status()["gpu_lease"] is None
    t.join(10)
    assert res["r"].status_code == 200
    assert env.chat("coder").status_code == 200
    assert env.order() == ["coder"]


# ---------------------------------------------------------------- assets (ferramentas falsas)
FAKE_TOOLS = Path(__file__).resolve().parent / "fake_assettools"


def _asset_env(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    e = Env(tmp_path, extra_cfg={"assetgen": {"allowed_roots": [str(tmp_path)]}},
            extra_env={"ORQ_ASSET_TOOLS": str(FAKE_TOOLS), "ORQ_BLENDER": str(FAKE_TOOLS / "blender"),
                       "ORQ_ASSET_CONDA": str(FAKE_TOOLS / "conda"), "ORQ_ASSET_PYTHON": sys.executable})
    return e, proj


def test_asset_texture_job_unloads_llm_queues_and_reloads(tmp_path):
    e, proj = _asset_env(tmp_path)
    try:
        assert e.chat("coder").status_code == 200
        res = {}
        t = threading.Thread(target=lambda: res.update(r=httpx.post(
            e.base + "/v1/assets/generate", json={"tipo": "textura", "prompt": "rusty steel plates",
                                                  "out_dir": str(proj)}, timeout=60)))
        t.start()
        assert _wait(lambda: (e.status()["gpu_lease"] or {}).get("held"), timeout=10)
        assert e.status()["current"] is None
        chat = {}
        c = threading.Thread(target=lambda: chat.update(r=e.chat("coder")))
        c.start()
        t.join(30)
        r = res["r"]
        assert r.status_code == 200, r.text
        rep = r.json()
        assert rep["ok"] and rep["llm_unloaded"] == "coder" and rep["llm_reload"] == "coder"
        d = Path(rep["dir"])
        assert d.parent == proj / "assets" / "generated" and d.name.startswith("rusty-steel-plates-")
        assert all(Path(f).exists() for f in rep["files"].values())
        assert (d / "preview_material.png").exists() and (d / "report.json").exists()
        c.join(20)
        assert chat["r"].status_code == 200
        assert e.order() == ["coder", "coder"]
        e.assert_exclusive()
        ev = [x["event"] for x in _events(e)]
        assert "gpu_lease_held" in ev and "gpu_lease_end" in ev
    finally:
        e.close()


def test_asset_model3d_job(tmp_path):
    e, proj = _asset_env(tmp_path)
    try:
        r = httpx.post(e.base + "/v1/assets/generate",
                       json={"tipo": "modelo3d", "prompt": "Fornalha industrial enferrujada", "out_dir": str(proj),
                             "tamanho_m": 1.8, "max_tris": 15000}, timeout=60)
        assert r.status_code == 200, r.text
        rep = r.json()
        assert rep["mesh"]["size_m"][2] == 1.8
        assert Path(rep["files"]["glb"]).name.startswith("fornalha-industrial-enferrujada")
        assert Path(rep["files"]["glb"]).exists() and Path(rep["previews"][0]).exists()
        assert e.status()["gpu_lease"] is None
    finally:
        e.close()


def test_asset_model3d_parts_job(tmp_path):
    e, proj = _asset_env(tmp_path)
    try:
        partes = [{"nome": "Porta", "descricao": "round cast iron door", "movimento": "dobradiça", "lado": "esquerda"},
                  {"nome": "registro", "descricao": "red valve handwheel", "movimento": "gira"},
                  {"nome": "fogo", "descricao": "small glowing window", "movimento": "efeito"}]
        r = httpx.post(e.base + "/v1/assets/generate",
                       json={"tipo": "modelo3d", "prompt": "Fornalha industrial", "out_dir": str(proj),
                             "tamanho_m": 1.8, "partes": partes}, timeout=60)
        assert r.status_code == 200, r.text
        rep = r.json()
        nos = rep["partes"]["nos"]
        assert set(nos) == {"corpo", "porta", "registro", "fx_fogo"}
        assert nos["porta"]["animacao"] == "abrir_porta"
        assert Path(rep["files"]["partes"]).exists() and len(rep["previews"]) == 3
        assert all(Path(x).exists() for x in rep["previews"])
        assert rep["mesh"]["size_m"][2] == 1.8 and "parts_s" in rep["times"]
        prompt = json.loads((Path(rep["dir"]) / "prompt.json").read_text())
        assert prompt["partes"][0]["movimento"] == "dobradica"
        log = (Path(rep["dir"]) / ".work" / "job.log").read_text()
        assert "Clearly visible: round cast iron door; red valve handwheel" in log   # (a referencia mostra as partes)
        assert e.status()["gpu_lease"] is None
    finally:
        e.close()


def test_asset_validate_parts_and_generator(tmp_path):
    from orq.assetgen import AssetError, validate
    base = {"tipo": "modelo3d", "prompt": "industrial furnace", "out_dir": str(tmp_path)}
    roots = [str(tmp_path)]
    assert validate(base, roots)["gerador"] is None and validate(base, roots)["partes"] is None
    assert validate({**base, "gerador": "rapido"}, roots)["gerador"] == "trellis"
    ok = validate({**base, "partes": [{"nome": "Porta Frontal", "descricao": "door", "movimento": "hinge",
                                       "lado": "left", "angulo_max": 90}]}, roots)["partes"][0]
    assert ok == {"nome": "porta_frontal", "descricao": "door", "movimento": "dobradica", "lado": "esquerda",
                  "angulo_max": 90.0}
    bad = [{"gerador": "xyz"},
           {"partes": [{"nome": "corpo", "descricao": "body", "movimento": "fixo"}]},
           {"partes": [{"nome": "a", "descricao": "door", "movimento": "voar"}]},
           {"partes": [{"nome": "a", "descricao": "door"}, {"nome": "a", "descricao": "lid"}]},
           {"partes": [{"nome": "a", "descricao": "door", "movimento": "gira", "eixo": "w"}]},
           {"partes": [{"nome": f"p{i}", "descricao": "x" * 3} for i in range(9)]},
           {"partes": [{"nome": "a", "descricao": "door"}], "gerador": "trellis"},
           {"tipo": "textura", "partes": [{"nome": "a", "descricao": "door"}]}]
    for b in bad:
        with pytest.raises(AssetError):
            validate({**base, **b}, roots)


def test_asset_validation(tmp_path):
    e, proj = _asset_env(tmp_path)
    try:
        def post(**b):
            return httpx.post(e.base + "/v1/assets/generate", json=b, timeout=10)
        assert post(tipo="som", prompt="x y z", out_dir=str(proj)).status_code == 422
        assert post(tipo="textura", prompt="rust", out_dir=str(proj / "nao-existe")).status_code == 422
        assert post(tipo="textura", prompt="rust", out_dir="/etc").status_code == 422
        assert post(tipo="modelo3d", prompt="rock", out_dir=str(proj), tamanho_m=-1).status_code == 422
        assert post(tipo="modelo3d", prompt="rock", out_dir=str(proj), gerador="xyz").status_code == 422
        assert e.status()["gpu_lease"] is None
    finally:
        e.close()


def test_asset_validate_generator(tmp_path):
    from orq.assetgen import AssetError, validate
    base = {"tipo": "modelo3d", "prompt": "mossy rock", "out_dir": str(tmp_path)}
    assert validate(base, [str(tmp_path)])["gerador"] is None   # (usa o padrao da config)
    assert validate({**base, "gerador": "rapido"}, [str(tmp_path)])["gerador"] == "trellis"
    assert validate({**base, "gerador": "Hunyuan"}, [str(tmp_path)])["gerador"] == "hy21"
    with pytest.raises(AssetError):
        validate({**base, "gerador": "xyz"}, [str(tmp_path)])


def test_asset_async_job_poll_and_cancel(tmp_path):
    e, proj = _asset_env(tmp_path)
    try:
        assert e.chat("coder").status_code == 200
        r = httpx.post(e.base + "/v1/assets/generate", json={"tipo": "textura", "prompt": "oak planks",
                                                             "out_dir": str(proj), "async": True}, timeout=10)
        assert r.status_code == 202
        jid = r.json()["job_id"]
        assert _wait(lambda: httpx.get(f"{e.base}/v1/assets/jobs/{jid}").json()["state"] == "done", timeout=30)
        res = httpx.get(f"{e.base}/v1/assets/jobs/{jid}").json()["result"]
        assert res["ok"] and Path(res["files"]["albedo"]).exists()
        # cancelar no meio solta a GPU e o LLM volta
        assert _wait(lambda: e.status()["current"] == "coder", timeout=15)
        r = httpx.post(e.base + "/v1/assets/generate", json={"tipo": "textura", "prompt": "oak planks",
                                                             "out_dir": str(proj), "async": True}, timeout=10)
        jid = r.json()["job_id"]
        assert _wait(lambda: httpx.get(f"{e.base}/v1/assets/jobs/{jid}").json()["phase"] == "texture", timeout=15)
        v = httpx.delete(f"{e.base}/v1/assets/jobs/{jid}", timeout=40).json()
        assert v["state"] == "cancelled"
        assert e.status()["gpu_lease"] is None
        assert _wait(lambda: e.status()["current"] == "coder", timeout=15)
        assert httpx.get(f"{e.base}/v1/assets/jobs/nao-existe").status_code == 404
    finally:
        e.close()
