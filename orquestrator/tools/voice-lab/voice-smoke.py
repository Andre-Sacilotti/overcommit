#!/usr/bin/env python3
"""Smoke/benchmark client for the local Voxtral + Kokoro voice gateway.

Examples:
  tools/voice-lab/voice-smoke.py --gateway http://127.0.0.1:8998
  tools/voice-lab/voice-smoke.py --wav docs/assets/voice-models/kokoro_pt_dora.wav
  tools/voice-lab/voice-smoke.py --repeat 3 --tools tools.json --out /tmp/bench.json

Without --wav it synthesizes a Portuguese question with Kokoro (pf_dora) and
uses that WAV as the user turn. It exercises /health, /v1/voice/turn,
/v1/voice/continue (when a tool call comes back), /v1/chat/completions and
/v1/audio/speech, and prints the timings reported by the gateway.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

import httpx

QUESTION = "Qual é a capital do Brasil? Responda em uma frase curta."
TOOL_RESULT = json.dumps({"result": "ok", "source": "voice-smoke"})


def health(base: str) -> dict:
    r = httpx.get(f"{base}/health", timeout=10)
    try:
        body = r.json()
    except ValueError:
        body = {"raw": r.text[:500]}
    return {"status_code": r.status_code, "body": body}


def synth_question(base: str, voice: str) -> bytes:
    r = httpx.post(
        f"{base}/v1/audio/speech",
        json={"input": QUESTION, "voice": voice, "response_format": "wav"},
        timeout=300,
    )
    r.raise_for_status()
    if not r.content.startswith(b"RIFF"):
        raise RuntimeError("Kokoro did not return a WAV")
    return r.content


def turn(base: str, wav: bytes, tools: list | None, voice_prompt: str, language: str) -> dict:
    data = {
        "system_prompt": "Você é o Scout, assistente de um Dot do OpenDots.",
        "voice_prompt": voice_prompt,
        "language": language,
        "speak": "true",
    }
    if tools:
        data["tools"] = json.dumps(tools)
    t0 = time.perf_counter()
    r = httpx.post(
        f"{base}/v1/voice/turn",
        files={"audio": ("turn.wav", wav, "audio/wav")},
        data=data,
        timeout=900,
    )
    wall = time.perf_counter() - t0
    r.raise_for_status()
    out = r.json()
    out["wall_s"] = round(wall, 2)
    return out


def continue_turn(base: str, answer: dict, tools: list | None, voice_prompt: str) -> dict | None:
    calls = answer.get("tool_calls") or []
    if not calls:
        return None
    messages = [
        {"role": "system", "content": "Você é o Scout, assistente de um Dot do OpenDots."},
        {"role": "user", "content": answer.get("transcript") or QUESTION},
        {"role": "assistant", "content": answer.get("text") or "", "tool_calls": calls},
    ]
    for call in calls:
        messages.append({
            "role": "tool",
            "tool_call_id": call.get("id") or "call_0",
            "name": (call.get("function") or {}).get("name") or "tool",
            "content": TOOL_RESULT,
        })
    body = {"messages": messages, "tools": tools, "voice_prompt": voice_prompt, "speak": True}
    t0 = time.perf_counter()
    r = httpx.post(f"{base}/v1/voice/continue", json=body, timeout=900)
    wall = time.perf_counter() - t0
    r.raise_for_status()
    out = r.json()
    out["wall_s"] = round(wall, 2)
    return out


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--gateway", default="http://127.0.0.1:8998")
    p.add_argument("--wav", type=Path)
    p.add_argument("--voice", default="pf_dora", help="Kokoro voice used to synthesize the question")
    p.add_argument("--voice-prompt", default="NATF0.pt")
    p.add_argument("--language", default="pt")
    p.add_argument("--tools", type=Path, help="JSON file with OpenAI tools")
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    base = args.gateway.rstrip("/")

    h = health(base)
    print(json.dumps(h, indent=2, ensure_ascii=False))
    if h["status_code"] != 200:
        print("health is not ok; aborting", file=sys.stderr)
        return 1

    tools = json.loads(args.tools.read_text()) if args.tools else None
    if args.wav:
        wav = args.wav.read_bytes()
        source = str(args.wav)
    else:
        wav = synth_question(base, args.voice)
        source = "kokoro-synthesized question"
    print(f"audio: {source} ({len(wav)} bytes)")

    results = []
    for i in range(args.repeat):
        out = turn(base, wav, tools, args.voice_prompt, args.language)
        cont = continue_turn(base, out, tools, args.voice_prompt)
        row = {
            "run": i + 1,
            "transcript": out.get("transcript"),
            "text": out.get("text"),
            "voice": out.get("voice"),
            "tool_calls": out.get("tool_calls") or [],
            "timings": out.get("timings"),
            "wall_s": out.get("wall_s"),
            "continue": None if cont is None else {
                "text": cont.get("text"),
                "timings": cont.get("timings"),
                "wall_s": cont.get("wall_s"),
            },
        }
        results.append(row)
        print(json.dumps(row, indent=2, ensure_ascii=False))

    totals = [r["timings"]["total_s"] for r in results if r.get("timings")]
    if totals:
        print(f"total_s: runs={totals} median={statistics.median(totals):.2f}")
    if args.out:
        args.out.write_text(json.dumps({
            "gateway": base,
            "audio_source": source,
            "voice_prompt": args.voice_prompt,
            "results": results,
        }, indent=2, ensure_ascii=False))
        print(f"saved {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
