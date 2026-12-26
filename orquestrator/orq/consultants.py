"""Orquestracao das consultas externas: cadeia auto, ledger, herdr e follow-up."""
from __future__ import annotations

import os
import secrets
import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bridge.harness import (
    Answer, ClaudeHarness, HarnessDisabled, HarnessError, HarnessTimeout,
    HarnessUnavailable, LocalHarness, OpenCodeHarness, Prepared,
)
from bridge.herdr import (
    Herdr, HerdrBlocked, HerdrError, HerdrNotReady, HerdrStalled, HerdrTimeout,
    HerdrUnavailable,
)
from bridge.prompts import followup_prompt, local_instruction, planner_prompt, review_prompt
from .config import load_bridge_config
from .store import Store


class ConsultError(RuntimeError):
    code = "consult_error"

    def __init__(self, message: str, *, code: str | None = None,
                 consult_id: str | None = None, attach: str | None = None):
        super().__init__(message)
        if code:
            self.code = code
        self.consult_id = consult_id
        self.attach = attach


class ConsultBlocked(ConsultError):
    code = "blocked"


class ConsultNotReady(ConsultError):
    code = "not_ready"


class ConsultDisabled(ConsultError):
    code = "disabled"


class ConsultBusy(ConsultError):
    code = "busy"


class ConsultTimeoutError(ConsultError):
    code = "timeout"


@dataclass
class OpenSession:
    consult_id: str
    kind: str
    consultant: str
    prepared: Prepared
    harness: Any
    agent_name: str
    pane_id: str
    workspace_id: str | None = None
    tab_id: str | None = None
    owns_workspace: bool = False
    owns_tab: bool = False
    timer: threading.Timer | None = None
    closed: bool = False
    meta: dict = field(default_factory=dict)


class Consultants:
    def __init__(self, config_path: str | Path, state_dir: str | Path | None = None):
        self.cfg = load_bridge_config(config_path)
        self.state_dir = Path(state_dir or self.cfg["state_dir"]).expanduser()
        (self.state_dir / "logs").mkdir(parents=True, exist_ok=True)
        (self.state_dir / "consults").mkdir(parents=True, exist_ok=True)
        self.store = Store(self.state_dir / "orq.db")
        cons = self.cfg["consultants"]
        self.herdr = Herdr(session=cons.get("herdr_session"), cwd=str(Path(config_path).resolve().parent))
        self.local = LocalHarness(self.cfg["scheduler_url"])
        self.timeout_s = float(cons.get("timeout_s", 2400))
        self.keep_open_s = float(cons.get("keep_open_s", 600))
        self.max_answer_bytes = int(cons.get("max_answer_bytes", 60_000))
        self.max_context_bytes = int(cons.get("max_context_bytes", 120_000))
        self._open: dict[str, OpenSession] = {}
        self._open_lock = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        for kind in ("planner", "reviewer"):
            for cid in self._specs(kind):
                self._locks[cid] = threading.Lock()

    # ------------------------------------------------------------------ specs
    def _specs(self, kind: str) -> dict:
        key = "planners" if kind == "planner" else "reviewers"
        return (self.cfg["consultants"].get(key) or {})

    def _spec(self, kind: str, cid: str) -> dict:
        spec = self._specs(kind).get(cid)
        if not spec:
            raise ConsultDisabled(f"consultor {cid!r} nao existe para {kind}")
        return spec

    def _enabled(self, kind: str, cid: str) -> bool:
        spec = self._specs(kind).get(cid) or {}
        default = bool(spec.get("enabled", False))
        return self.store.is_consultant_enabled(kind, cid, default=default)

    def _chain(self, kind: str) -> list[str]:
        cons = self.cfg["consultants"]
        specs = self._specs(kind)
        chain = [c for c in (cons.get("chain") or []) if c in specs]
        if not chain:
            chain = list(specs)
        return chain

    def _lock(self, cid: str) -> threading.Lock:
        return self._locks.setdefault(cid, threading.Lock())

    # ------------------------------------------------------------------ arquivos/ledger
    def _new_id(self, kind: str) -> str:
        prefix = "pl" if kind == "planner" else "rv"
        return f"orq-{prefix}-{time.strftime('%H%M%S')}-{secrets.token_hex(2)}"

    def _prompt_path(self, cid: str) -> Path:
        return self.state_dir / "consults" / f"{cid}.prompt.md"

    def _answer_path(self, cid: str) -> Path:
        return self.state_dir / "consults" / f"{cid}.answer.md"

    def _save(self, path: Path, text: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _ledger_start(self, cid: str, kind: str, consultant: str, spec: dict,
                      prompt: str, cwd: str) -> dict:
        now = time.time()
        rec = {
            "id": cid, "kind": kind, "consultant": consultant,
            "harness": spec.get("harness"), "model": spec.get("model"),
            "effort": spec.get("effort"), "cwd": cwd, "status": "starting",
            "started_ts": now, "turns": 1,
            "prompt_path": str(self._prompt_path(cid)),
            "answer_path": str(self._answer_path(cid)),
        }
        self._save(self._prompt_path(cid), prompt)
        self.store.create_consult(rec)
        return rec

    def _ledger_update(self, cid: str, **fields):
        self.store.update_consult(cid, **fields)

    def _finish_answer(self, cid: str, answer: Answer, rec: dict, cid_open: str | None = None):
        text = answer.text or ""
        self._save(self._answer_path(cid), text)
        now = time.time()
        self._ledger_update(
            cid, status="done", ended_ts=now,
            duration_s=round(now - (rec.get("started_ts") or now), 1),
            prompt_tokens=answer.prompt_tokens, completion_tokens=answer.completion_tokens,
            cache_read_tokens=answer.cache_read_tokens, cache_write_tokens=answer.cache_write_tokens,
            cost_usd=answer.cost_usd, transcript_path=answer.transcript_path,
            model=answer.model or rec.get("model"), effort=answer.effort or rec.get("effort"),
        )
        return {
            "consult_id": cid,
            "consultant": rec.get("consultant"),
            "harness": rec.get("harness"),
            "model": answer.model or rec.get("model"),
            "effort": answer.effort or rec.get("effort"),
            "status": "done",
            "duration_s": round(now - (rec.get("started_ts") or now), 1),
            "prompt_tokens": answer.prompt_tokens,
            "completion_tokens": answer.completion_tokens,
            "cache_read_tokens": answer.cache_read_tokens,
            "cost_usd": answer.cost_usd,
            "transcript_path": answer.transcript_path,
            "answer_path": str(self._answer_path(cid)),
            "text": text,
        }

    # ------------------------------------------------------------------ layout/herdr
    def _make_layout(self, cid: str, cwd: str, prepared: Prepared) -> tuple[str, str | None, str, bool, bool]:
        """Devolve (pane_id, tab_id, workspace_id, owns_tab, owns_workspace)."""
        current_ws = os.environ.get("HERDR_WORKSPACE_ID") if self.herdr.socket_path else None
        if current_ws:
            tab = self.herdr.tab_create(current_ws, cwd, cid, env=prepared.env)
            return tab["pane_id"], tab["tab_id"], current_ws, True, False
        ws = self.herdr.workspace_create(cwd, cid, env=prepared.env)
        return ws["pane_id"], ws["tab_id"], ws["workspace_id"], False, True

    def _close_layout(self, s: OpenSession):
        if s.closed:
            return
        s.closed = True
        if s.timer is not None:
            s.timer.cancel()
        try:
            self.herdr.pane_close(s.pane_id)
        except HerdrError:
            pass
        if s.owns_tab and s.tab_id:
            try:
                self.herdr.tab_close(s.tab_id)
            except HerdrError:
                pass
        if s.owns_workspace and s.workspace_id:
            try:
                self.herdr.workspace_close(s.workspace_id)
            except HerdrError:
                pass
        try:
            s.harness.close(s.prepared)
        except Exception:
            pass
        with self._open_lock:
            self._open.pop(s.consult_id, None)

    def _register_open(self, s: OpenSession, keep: bool = False):
        with self._open_lock:
            self._open[s.consult_id] = s
        if keep:
            return
        if self.keep_open_s <= 0:
            self._close_layout(s)
            return
        t = threading.Timer(self.keep_open_s, self._close_layout, args=(s,))
        t.daemon = True
        s.timer = t
        t.start()

    def _touch_timer(self, s: OpenSession):
        if s.timer is not None:
            s.timer.cancel()
        if self.keep_open_s > 0:
            t = threading.Timer(self.keep_open_s, self._close_layout, args=(s,))
            t.daemon = True
            s.timer = t
            t.start()

    # ------------------------------------------------------------------ uma consulta
    def _consult_one(self, kind: str, cid: str, task: str, cwd: str,
                     prompt: str, meta: dict) -> dict:
        spec = self._spec(kind, cid)
        lock = self._lock(cid)
        if not lock.acquire(blocking=False):
            raise ConsultBusy(f"consultor {cid} ja esta atendendo outra consulta")
        consult_id = self._new_id(kind)
        rec = self._ledger_start(consult_id, kind, cid, spec, prompt, cwd)
        try:
            if spec.get("harness") == "local":
                return self._consult_local(consult_id, cid, spec, prompt, rec)
            return self._consult_external(consult_id, kind, cid, spec, prompt, cwd, rec, meta)
        finally:
            lock.release()

    def _consult_local(self, consult_id: str, cid: str, spec: dict, prompt: str, rec: dict) -> dict:
        self._ledger_update(consult_id, status="running")
        try:
            answer = self.local.run(prompt, spec, timeout_s=self.timeout_s)
        except HarnessDisabled as e:
            self._ledger_update(consult_id, status="error", ended_ts=time.time(), error=str(e))
            raise ConsultDisabled(str(e), consult_id=consult_id) from e
        except (HarnessUnavailable, HarnessError) as e:
            self._ledger_update(consult_id, status="error", ended_ts=time.time(), error=str(e))
            raise ConsultError(str(e), consult_id=consult_id) from e
        if not answer.text:
            self._ledger_update(consult_id, status="error", ended_ts=time.time(),
                                error="modelo local respondeu vazio")
            raise ConsultError("modelo local respondeu vazio", consult_id=consult_id)
        return self._finish_answer(consult_id, answer, rec)

    def _consult_external(self, consult_id: str, kind: str, cid: str, spec: dict,
                          prompt: str, cwd: str, rec: dict, meta: dict) -> dict:
        harness_name = spec.get("harness")
        if harness_name == "claude":
            harness = ClaudeHarness()
        elif harness_name == "opencode":
            harness = OpenCodeHarness(self.state_dir)
        else:
            raise ConsultDisabled(f"harness {harness_name!r} desconhecido", consult_id=consult_id)

        prepared = None
        pane = tab = workspace = None
        owns_tab = owns_workspace = False
        registered: OpenSession | None = None
        try:
            prepared = harness.prepare(cwd, consult_id, spec)
            pane, tab, workspace, owns_tab, owns_workspace = self._make_layout(
                consult_id, cwd, prepared)
            registered = OpenSession(
                consult_id=consult_id, kind=kind, consultant=cid, prepared=prepared,
                harness=harness, agent_name=consult_id, pane_id=pane, tab_id=tab,
                workspace_id=workspace, owns_tab=owns_tab, owns_workspace=owns_workspace,
                meta=meta,
            )
            ledger_meta = {**meta, "owns_tab": owns_tab, "owns_workspace": owns_workspace,
                           "pane_id": pane, "tab_id": tab, "workspace_id": workspace}
            if prepared.server is not None:
                ledger_meta["opencode_port"] = prepared.server.port
                ledger_meta["opencode_pid"] = (prepared.server.proc.pid
                                               if prepared.server.proc else None)
            self._ledger_update(consult_id, status="running", pane_id=pane, tab_id=tab,
                                workspace_id=workspace, session_id=prepared.session_id,
                                herdr_name=consult_id,
                                transcript_path=prepared.transcript_path,
                                meta_json=json.dumps(ledger_meta, ensure_ascii=False))
            try:
                self.herdr.agent_start(consult_id, prepared.kind, pane,
                                       prepared.args, timeout_ms=120_000)
            except (HerdrBlocked, HerdrNotReady) as e:
                self._register_open(registered, keep=True)
                self._ledger_update(consult_id, status="blocked", error=str(e),
                                    ended_ts=time.time())
                raise ConsultNotReady(
                    f"consultor {cid} nao ficou pronto ({e.code}). Anexe com "
                    f"`{self.herdr.attach_hint()}` e verifique a tela; nada foi aprovado.",
                    consult_id=consult_id, attach=self.herdr.attach_hint()) from e
            except (HerdrTimeout, HerdrStalled) as e:
                self._close_layout(registered)
                self._ledger_update(consult_id, status="timeout", error=str(e),
                                    ended_ts=time.time())
                raise ConsultTimeoutError(str(e), consult_id=consult_id) from e
            except (HerdrUnavailable, HerdrError) as e:
                self._close_layout(registered)
                self._ledger_update(consult_id, status="error", error=str(e),
                                    ended_ts=time.time())
                raise ConsultError(str(e), consult_id=consult_id) from e
            harness.mark_start(prepared)
            self._ledger_update(consult_id, transcript_path=prepared.transcript_path,
                                session_id=prepared.session_id)
            try:
                self.herdr.agent_prompt(consult_id, prompt, wait=True,
                                        timeout_ms=int(self.timeout_s * 1000))
            except HerdrBlocked as e:
                self._register_open(registered, keep=True)
                self._ledger_update(consult_id, status="blocked",
                                    error=str(e), ended_ts=time.time(),
                                    duration_s=round(time.time() - rec["started_ts"], 1))
                raise ConsultBlocked(
                    f"consultor {cid} esta bloqueado esperando aprovacao no herdr. "
                    f"Nada foi aprovado. Anexe com `{self.herdr.attach_hint()}` e resolva "
                    f"a pendencia; depois use consult_followup('{consult_id}', 'continuar') "
                    f"ou consult_close('{consult_id}').",
                    consult_id=consult_id, attach=self.herdr.attach_hint()) from e
            except HerdrNotReady as e:
                self._register_open(registered, keep=True)
                self._ledger_update(consult_id, status="blocked", error=str(e),
                                    ended_ts=time.time())
                raise ConsultNotReady(
                    f"consultor {cid} nao ficou pronto (agent_not_ready). Anexe com "
                    f"`{self.herdr.attach_hint()}` e verifique a tela; nada foi aprovado.",
                    consult_id=consult_id, attach=self.herdr.attach_hint()) from e
            except (HerdrTimeout, HerdrStalled) as e:
                self._close_layout(registered)
                self._ledger_update(consult_id, status="timeout", error=str(e),
                                    ended_ts=time.time(),
                                    duration_s=round(time.time() - rec["started_ts"], 1))
                raise ConsultTimeoutError(
                    f"consulta {consult_id} excedeu o tempo ({self.timeout_s:.0f}s); "
                    f"a aba foi fechada. Detalhe: {e}", consult_id=consult_id) from e
            except (HerdrUnavailable, HerdrError) as e:
                self._close_layout(registered)
                self._ledger_update(consult_id, status="error", error=str(e),
                                    ended_ts=time.time())
                raise ConsultError(str(e), consult_id=consult_id) from e

            answer = harness.read_answer(prepared)
            if not answer.text:
                raise HarnessError("harness terminou sem texto de resposta")
            result = self._finish_answer(consult_id, answer, rec)
            self._register_open(registered)
            return result
        except ConsultError:
            raise
        except (HerdrTimeout, HerdrStalled) as e:
            if registered is not None:
                self._close_layout(registered)
            elif prepared is not None:
                try:
                    harness.close(prepared)
                except Exception:
                    pass
                self._close_raw_layout(pane, tab, workspace, owns_tab, owns_workspace)
            self._ledger_update(consult_id, status="timeout", error=str(e),
                                ended_ts=time.time())
            raise ConsultTimeoutError(str(e), consult_id=consult_id) from e
        except (HerdrUnavailable, HerdrError) as e:
            if registered is not None:
                self._close_layout(registered)
            elif prepared is not None:
                try:
                    harness.close(prepared)
                except Exception:
                    pass
                self._close_raw_layout(pane, tab, workspace, owns_tab, owns_workspace)
            self._ledger_update(consult_id, status="error", error=str(e),
                                ended_ts=time.time())
            raise ConsultError(str(e), consult_id=consult_id) from e
        except (HarnessError, HarnessUnavailable, HarnessTimeout) as e:
            if registered is not None:
                self._close_layout(registered)
            elif prepared is not None:
                try:
                    harness.close(prepared)
                except Exception:
                    pass
                self._close_raw_layout(pane, tab, workspace, owns_tab, owns_workspace)
            self._ledger_update(consult_id, status="error", error=str(e),
                                ended_ts=time.time())
            raise ConsultError(str(e), consult_id=consult_id) from e
        except BaseException:
            if registered is not None:
                self._close_layout(registered)
            elif prepared is not None:
                try:
                    harness.close(prepared)
                except Exception:
                    pass
                self._close_raw_layout(pane, tab, workspace, owns_tab, owns_workspace)
            raise

    def _close_raw_layout(self, pane, tab, workspace, owns_tab, owns_workspace):
        if pane:
            try:
                self.herdr.pane_close(pane)
            except HerdrError:
                pass
        if owns_tab and tab:
            try:
                self.herdr.tab_close(tab)
            except HerdrError:
                pass
        if owns_workspace and workspace:
            try:
                self.herdr.workspace_close(workspace)
            except HerdrError:
                pass

    # ------------------------------------------------------------------ API publica
    def consult_planner(self, task: str, consultant: str = "auto",
                        context_files: list[str] | None = None,
                        cwd: str | None = None) -> dict:
        cwd = self._cwd(cwd)
        prompt = planner_prompt(task, cwd, context_files, self.max_context_bytes)
        return self._run_chain("planner", consultant, task, cwd, prompt, {})

    def adversarial_review(self, target: str, focus: str = "", cwd: str | None = None,
                           consultant: str = "auto") -> dict:
        cwd = self._cwd(cwd)
        prompt = review_prompt(target, focus, cwd, self.max_context_bytes)
        return self._run_chain("reviewer", consultant, target, cwd, prompt, {"focus": focus})

    def _cwd(self, cwd: str | None) -> str:
        path = Path(cwd or os.getcwd()).expanduser().resolve()
        if not path.is_dir():
            raise ConsultError(f"cwd invalido: {path}")
        return str(path)

    def _run_chain(self, kind: str, requested: str, task: str, cwd: str,
                   prompt: str, meta: dict) -> dict:
        if requested != "auto":
            cid = requested
            if not self._specs(kind).get(cid):
                raise ConsultDisabled(f"consultor {cid!r} nao existe para {kind}")
            if not self._enabled(kind, cid):
                raise ConsultDisabled(
                    f"consultor {cid} desligado; ligue com `bin/orq "
                    f"{'planners' if kind == 'planner' else 'reviewers'} enable {cid}` "
                    f"ou no dashboard")
            return self._consult_one(kind, cid, task, cwd, prompt, meta)

        chain = self._chain(kind)
        errors: list[str] = []
        for cid in chain:
            if not self._enabled(kind, cid):
                continue
            if kind == "planner" and cid == "local":
                # decisao do usuario: auto termina no local devolvendo a instrucao do omp
                return self._delegate_local(kind, cid, task, cwd, prompt, meta, errors)
            try:
                return self._consult_one(kind, cid, task, cwd, prompt, meta)
            except (ConsultBlocked, ConsultNotReady):
                raise
            except ConsultBusy as e:
                errors.append(f"{cid}: {e}")
                continue
            except (ConsultDisabled, ConsultError) as e:
                errors.append(f"{cid}: {e}")
                continue
        # nenhum externo respondeu; se o local estiver ligado, devolve a instrucao
        if kind == "planner" and "local" in self._specs(kind) and self._enabled(kind, "local"):
            return self._delegate_local(kind, "local", task, cwd, prompt, meta, errors)
        detail = ("; ".join(errors) if errors else "nenhum consultor habilitado")
        raise ConsultError(f"nenhum consultor de {kind} disponivel: {detail}")

    def _delegate_local(self, kind: str, cid: str, task: str, cwd: str,
                        prompt: str, meta: dict, errors: list[str]) -> dict:
        consult_id = self._new_id(kind)
        rec = self._ledger_start(consult_id, kind, cid,
                                 {"harness": "omp-task", "model": "planner",
                                  "enabled": True}, prompt, cwd)
        text = local_instruction(task, cwd)
        if errors:
            text = ("Tentativas anteriores falharam:\n- " + "\n- ".join(errors) + "\n\n" + text)
        self._save(self._answer_path(consult_id), text)
        now = time.time()
        self._ledger_update(consult_id, status="delegated", ended_ts=now,
                            duration_s=round(now - rec["started_ts"], 1),
                            error=("; ".join(errors) if errors else None))
        return {
            "consult_id": consult_id, "consultant": "local", "harness": "omp-task",
            "model": "planner", "status": "delegated",
            "answer_path": str(self._answer_path(consult_id)),
            "text": text,
        }

    def followup(self, consult_id: str, message: str) -> dict:
        with self._open_lock:
            s = self._open.get(consult_id)
        if s is None:
            raise ConsultError(
                f"consulta {consult_id} nao esta mais aberta; abra uma nova consulta",
                consult_id=consult_id)
        rec = self.store.get_consult(consult_id) or {}
        if s.prepared.harness == "claude":
            s.harness.mark_start(s.prepared)
        prompt = followup_prompt(message)
        self._save(self.state_dir / "consults" / f"{consult_id}.followup-{time.strftime('%H%M%S')}.md",
                   prompt)
        try:
            self.herdr.agent_prompt(s.agent_name, prompt, wait=True,
                                    timeout_ms=int(self.timeout_s * 1000))
        except HerdrBlocked as e:
            self._ledger_update(consult_id, status="blocked", error=str(e))
            raise ConsultBlocked(
                f"consultor bloqueado de novo; anexe com `{self.herdr.attach_hint()}` "
                f"e resolva a pendencia.", consult_id=consult_id,
                attach=self.herdr.attach_hint()) from e
        except (HerdrTimeout, HerdrStalled) as e:
            self._ledger_update(consult_id, status="timeout", error=str(e))
            raise ConsultTimeoutError(str(e), consult_id=consult_id) from e
        except HerdrError as e:
            self._ledger_update(consult_id, status="error", error=str(e))
            raise ConsultError(str(e), consult_id=consult_id) from e
        try:
            answer = s.harness.read_answer(s.prepared)
        except HarnessError as e:
            self._ledger_update(consult_id, status="error", error=str(e))
            raise ConsultError(str(e), consult_id=consult_id) from e
        if not answer.text:
            raise ConsultError("follow-up terminou sem texto", consult_id=consult_id)
        # acrescenta ao answer.md
        old = ""
        ap = self._answer_path(consult_id)
        if ap.exists():
            old = ap.read_text(encoding="utf-8")
        self._save(ap, old + "\n\n---\n\n## Follow-up\n\n" + answer.text)
        turns = int(rec.get("turns") or 1) + 1
        now = time.time()
        self._ledger_update(
            consult_id, status="done", turns=turns, ended_ts=now,
            duration_s=round(now - (rec.get("started_ts") or now), 1),
            prompt_tokens=answer.prompt_tokens or rec.get("prompt_tokens"),
            completion_tokens=answer.completion_tokens or rec.get("completion_tokens"),
            cache_read_tokens=answer.cache_read_tokens or rec.get("cache_read_tokens"),
            cost_usd=answer.cost_usd if answer.cost_usd is not None else rec.get("cost_usd"),
            transcript_path=answer.transcript_path or rec.get("transcript_path"),
        )
        self._touch_timer(s)
        return {
            "consult_id": consult_id, "consultant": s.consultant,
            "model": answer.model, "status": "done", "turns": turns,
            "prompt_tokens": answer.prompt_tokens,
            "completion_tokens": answer.completion_tokens,
            "text": answer.text, "answer_path": str(ap),
        }

    def close(self, consult_id: str) -> dict:
        with self._open_lock:
            s = self._open.get(consult_id)
        if s is None:
            rec = self.store.get_consult(consult_id)
            return {"consult_id": consult_id, "status": rec.get("status") if rec else "not_found",
                    "closed": False, "note": "consulta ja estava fechada ou nao existe"}
        self._close_layout(s)
        rec = self.store.get_consult(consult_id) or {}
        if rec.get("status") == "blocked":
            self._ledger_update(consult_id, status="closed", ended_ts=time.time())
        return {"consult_id": consult_id, "status": "closed", "closed": True}

    def status(self) -> dict:
        cons = self.cfg["consultants"]
        specs = {}
        for kind in ("planner", "reviewer"):
            specs[kind] = {
                cid: {"model": spec.get("model"), "harness": spec.get("harness"),
                      "effort": spec.get("effort"), "enabled": self._enabled(kind, cid)}
                for cid, spec in self._specs(kind).items()
            }
        herdr_info: dict = {"up": False}
        try:
            agents = self.herdr.agent_list()
            herdr_info = {"up": True, "session": self.herdr.session or "corrente",
                          "attach": self.herdr.attach_hint(),
                          "agents": [a for a in agents if str(a.get("name", "")).startswith("orq-")]}
        except HerdrError as e:
            herdr_info = {"up": False, "error": str(e),
                          "attach": self.herdr.attach_hint()}
        with self._open_lock:
            open_ids = list(self._open)
        return {
            "ok": True,
            "chain": {"planner": [c for c in self._chain("planner") if self._enabled("planner", c)],
                      "reviewer": [c for c in self._chain("reviewer") if self._enabled("reviewer", c)]},
            "consultants": specs,
            "herdr": herdr_info,
            "open": open_ids,
            "recent": self.store.list_consults(20),
        }

    def close_all(self):
        with self._open_lock:
            sessions = list(self._open.values())
        for s in sessions:
            self._close_layout(s)
        self.store.close()
