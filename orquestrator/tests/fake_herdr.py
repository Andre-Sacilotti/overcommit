#!/usr/bin/env python3
"""Fake da CLI do herdr para testes da ponte (sem servidor/TUI reais).

Estado em FAKE_HERDR_STATE (default /tmp/opencode/fake-herdr). Log de chamadas em
FAKE_HERDR_LOG. `agent prompt` responde "RESPOSTA FALSA" e cria o transcript do
Claude; se o prompt contiver BLOCK, devolve agent_blocked.
"""
import json
import os
import sys
from pathlib import Path

STATE = Path(os.environ.get("FAKE_HERDR_STATE", "/tmp/opencode/fake-herdr"))
STATE.mkdir(parents=True, exist_ok=True)
LOG = Path(os.environ.get("FAKE_HERDR_LOG", str(STATE / "calls.jsonl")))
HOME = Path(os.path.expanduser("~"))
AGENT = STATE / "agent.json"


def log(args):
    with LOG.open("a") as f:
        f.write(json.dumps(args, ensure_ascii=False) + "\n")


def out(obj, code=0):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    raise SystemExit(code)


def err(code, message, kind="herdr_error"):
    sys.stderr.write(json.dumps({"error": {"code": code, "message": message}}) + "\n")
    raise SystemExit(1)


def load_agent():
    try:
        return json.loads(AGENT.read_text())
    except (OSError, ValueError):
        return {}


def save_agent(d):
    AGENT.write_text(json.dumps(d, ensure_ascii=False))


def transcript_for_claude(session_id: str) -> Path:
    d = HOME / ".claude" / "projects" / "-fake"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{session_id}.jsonl"


def append_transcript(path: Path, entries: list[dict]):
    with path.open("a") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


def main():
    args = sys.argv[1:]
    if args[:1] == ["--session"]:
        args = args[2:]
    log(args)
    if not args:
        err("invalid", "sem comando")

    # status/api
    if args[:2] == ["status", "server"]:
        sys.stdout.write("status: running\nversion: 0.9.5\nendpoint_compatible: yes\n")
        return 0
    if args[:2] == ["api", "snapshot"]:
        out({"result": {"type": "snapshot"}})

    # layout
    if args[:2] == ["workspace", "create"]:
        n = int((STATE / "ws").read_text()) + 1 if (STATE / "ws").exists() else 1
        (STATE / "ws").write_text(str(n))
        wid = f"w{n}"
        out({"result": {"workspace": {"workspace_id": wid}, "tab": {"tab_id": f"{wid}:t1"},
                        "root_pane": {"pane_id": f"{wid}:p1"}}})
    if args[:2] == ["tab", "create"]:
        n = int((STATE / "tab").read_text()) + 1 if (STATE / "tab").exists() else 1
        (STATE / "tab").write_text(str(n))
        ws = args[args.index("--workspace") + 1] if "--workspace" in args else "w1"
        out({"result": {"tab": {"tab_id": f"{ws}:t{n}"},
                        "root_pane": {"pane_id": f"{ws}:p{n}"}}})

    # agentes
    if args[:2] == ["agent", "start"]:
        name = args[2]
        kind = args[args.index("--kind") + 1] if "--kind" in args else "shell"
        pane = args[args.index("--pane") + 1] if "--pane" in args else "w1:p1"
        extra = args[args.index("--") + 1:] if "--" in args else []
        d = {"name": name, "kind": kind, "pane": pane, "args": extra, "status": "idle"}
        if kind == "claude":
            sid = extra[extra.index("--session-id") + 1] if "--session-id" in extra else "fake-sid"
            path = transcript_for_claude(sid)
            append_transcript(path, [{"type": "mode", "mode": "normal", "sessionId": sid},
                                     {"type": "session-owner", "sessionId": sid}])
            d["session_id"] = sid
            d["transcript"] = str(path)
        save_agent(d)
        out({"result": {"agent": {"name": name, "agent": kind, "pane_id": pane,
                                  "agent_status": "idle", "interactive_ready": True}}})
    if args[:2] == ["agent", "prompt"]:
        target = args[2]
        text = args[3] if len(args) > 3 else ""
        d = load_agent()
        if "BLOCK" in text:
            err("agent_blocked", "approval required")
        if d.get("kind") == "claude" and d.get("transcript"):
            p = Path(d["transcript"])
            append_transcript(p, [
                {"type": "user", "message": {"role": "user", "content": text[:200]}},
                {"type": "assistant", "effort": "max", "message": {
                    "id": "msg_fake", "role": "assistant", "model": "claude-sonnet-5-5",
                    "content": [{"type": "text", "text": "RESPOSTA FALSA: plano em 3 passos."}],
                    "usage": {"input_tokens": 10, "output_tokens": 5,
                              "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    "stop_reason": "end_turn"}},
            ])
        d["status"] = "done"
        save_agent(d)
        out({"result": {"agent": {"name": target, "agent_status": "done",
                                  "pane_id": d.get("pane", "w1:p1"),
                                  "completion_seq": 2}}})
    if args[:2] == ["agent", "get"]:
        d = load_agent()
        out({"result": {"agent": {"name": d.get("name", "orq-test"),
                                  "agent": d.get("kind", "claude"),
                                  "pane_id": d.get("pane", "w1:p1"),
                                  "agent_status": d.get("status", "idle"),
                                  "completion_seq": 2, "interactive_ready": True}}})
    if args[:2] == ["agent", "list"]:
        d = load_agent()
        agents = [{"name": d.get("name"), "agent": d.get("kind"), "pane_id": d.get("pane"),
                   "agent_status": d.get("status", "idle")}] if d else []
        out({"result": {"agents": agents}})
    if args[:2] == ["agent", "read"]:
        sys.stdout.write("tela fake do agente\n")
        return 0

    # fechamento
    if args[0] == "pane" and len(args) >= 2 and args[1] == "close":
        out({"result": {"type": "pane_closed", "pane_id": args[2] if len(args) > 2 else ""}})
    if args[0] == "tab" and len(args) >= 2 and args[1] == "close":
        out({"result": {"type": "tab_closed", "tab_id": args[2] if len(args) > 2 else ""}})
    if args[0] == "workspace" and len(args) >= 2 and args[1] == "close":
        out({"result": {"type": "workspace_closed",
                        "workspace_id": args[2] if len(args) > 2 else ""}})

    err("invalid", f"comando fake nao implementado: {args}")


if __name__ == "__main__":
    sys.exit(main())
