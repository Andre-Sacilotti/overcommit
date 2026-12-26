#!/usr/bin/env python3
"""End-to-end test for the local PersonaPlex Moshi server.

Sends a WAV through /api/chat (Opus 24 kHz), records the server audio/text and
reports timing. Use the service venv:
  ~/strata/services/personaplex-venv/bin/python tools/personaplex-test.py \
      INPUT.wav OUT.wav [--prompt TEXT] [--voice NATF0.pt]

The server handles one session at a time; do not run this while the web UI is
connected. Requires 24 kHz mono input (the upstream test WAVs are 24 kHz).
"""
import argparse
import asyncio
import json
import time
import wave
from pathlib import Path

import aiohttp
import numpy as np
import sphn

FRAME = 1920  # 80 ms at 24 kHz
SR = 24000


def load_wav(path: str) -> np.ndarray:
    data, sr = sphn.read(path)
    if sr != SR:
        raise SystemExit(f"expected {SR} Hz, got {sr}")
    if data.ndim == 2:
        data = data.mean(axis=0)
    return np.asarray(data, dtype=np.float32)


def save_wav(path: str, pcm: np.ndarray) -> None:
    pcm = np.clip(pcm, -1.0, 1.0)
    ints = (pcm * 32767.0).astype(np.int16)
    with wave.open(path, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(SR)
        f.writeframes(ints.tobytes())


async def run(args) -> dict:
    speech = load_wav(args.input)
    if args.interrupt:
        other = load_wav(args.interrupt)
        cut = int(args.interrupt_at * SR)
        speech = np.concatenate([speech[:cut], other])
    silence = np.zeros(int(SR * args.tail_silence), dtype=np.float32)
    pcm_in = np.concatenate([speech, silence])

    writer = sphn.OpusStreamWriter(SR)
    reader = sphn.OpusStreamReader(SR)

    stats = {
        "input_s": len(speech) / SR,
        "sent_frames": 0,
        "sent_audio_s": 0.0,
        "first_audio_t": None,
        "first_text_t": None,
        "audio_chunks": 0,
        "opus_bytes": 0,
        "pcm_out": [],
        "text": [],
        "chunks": [],
    }
    t0 = time.monotonic()

    url = f"http://127.0.0.1:{args.port}/api/chat"
    params = {
        "text_prompt": args.prompt,
        "voice_prompt": args.voice,
    }
    if args.seed is not None:
        # The 4-bit fork reads request["seed"]; only send it if patched.
        params["seed"] = str(args.seed)
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.ws_connect(url, params=params, heartbeat=None, max_msg_size=0) as ws:
            handshake = await asyncio.wait_for(ws.receive(), timeout=30)
            if handshake.type != aiohttp.WSMsgType.BINARY or handshake.data[:1] != b"\x00":
                raise SystemExit(f"bad handshake: {handshake.type} {handshake.data[:16]!r}")
            print(f"handshake ok after {time.monotonic()-t0:.2f}s")

            async def recv_loop():
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        kind, payload = msg.data[0], msg.data[1:]
                        now = time.monotonic() - t0
                        if kind == 1:
                            reader.append_bytes(payload)
                            pcm = reader.read_pcm()
                            if pcm.shape[-1]:
                                stats["audio_chunks"] += 1
                                stats["opus_bytes"] += len(payload)
                                stats["pcm_out"].append(pcm.copy())
                                if stats["first_audio_t"] is None:
                                    stats["first_audio_t"] = now
                                    print(f"first server audio at {now:.2f}s")
                                stats["chunks"].append((round(now, 2), int(pcm.shape[-1])))
                        elif kind == 2:
                            text = payload.decode("utf-8", "replace")
                            stats["text"].append(text)
                            if stats["first_text_t"] is None:
                                stats["first_text_t"] = now
                                print(f"first server text at {now:.2f}s: {text!r}")
                    elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                                      aiohttp.WSMsgType.ERROR):
                        break

            recv_task = asyncio.create_task(recv_loop())

            # Stream 80 ms frames in real time (like the browser client).
            next_t = time.monotonic()
            for i in range(0, len(pcm_in) - FRAME + 1, FRAME):
                chunk = pcm_in[i:i + FRAME]
                writer.append_pcm(chunk)
                opus = writer.read_bytes()
                if opus:
                    await ws.send_bytes(b"\x01" + opus)
                    stats["sent_frames"] += 1
                    stats["sent_audio_s"] += FRAME / SR
                next_t += FRAME / SR
                delay = next_t - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
            stats["send_done_t"] = time.monotonic() - t0
            print(f"input sent: {stats['sent_audio_s']:.1f}s in {stats['send_done_t']:.1f}s "
                  f"({stats['sent_frames']} frames)")

            # Keep the socket open briefly so the model can finish its reply.
            await asyncio.sleep(args.post_wait)
            stats["close_t"] = time.monotonic() - t0
            await ws.close()
            recv_task.cancel()
            try:
                await recv_task
            except asyncio.CancelledError:
                pass

    out = np.concatenate(stats.pop("pcm_out")) if stats["pcm_out"] else np.zeros(0, dtype=np.float32)
    stats["output_s"] = len(out) / SR
    save_wav(args.output, out)
    stats["text"] = "".join(stats["text"])
    # Timeline buckets: seconds with server audio.
    buckets = {}
    for t, n in stats.pop("chunks"):
        b = int(t)
        buckets[b] = buckets.get(b, 0) + n
    stats["audio_by_second"] = {k: round(v / SR, 2) for k, v in sorted(buckets.items())}
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--prompt", default=(
        "You are a wise and friendly teacher. Answer questions or provide advice "
        "in a clear and engaging way."))
    ap.add_argument("--voice", default="NATF0.pt")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--port", type=int, default=8998)
    ap.add_argument("--tail-silence", type=float, default=15.0)
    ap.add_argument("--post-wait", type=float, default=2.0)
    ap.add_argument("--interrupt", help="WAV played after --interrupt-at seconds")
    ap.add_argument("--interrupt-at", type=float, default=8.0)
    args = ap.parse_args()
    stats = asyncio.run(run(args))
    Path(args.output + ".json").write_text(json.dumps(stats, indent=2, ensure_ascii=False))
    print(json.dumps(stats, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
