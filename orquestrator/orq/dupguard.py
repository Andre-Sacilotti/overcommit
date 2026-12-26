"""Pedido duplicado do opencode 2.4.x (medido em 01/12/2026).

Quando uma ferramenta termina, o opencode as vezes manda DOIS pedidos da mesma sessao com 15-50 ms de diferenca e
parametros identicos: o do passo (N mensagens) e, logo depois, um com N-1 mensagens (uma visao atrasada da
historia). So a resposta do primeiro e gravada no banco do opencode; a do segundo e descartada. Hoje foram 10
em ~1.500 pedidos (sessoes principais e subagentes).

No motor o segundo pedido custa caro: ele nao alcanca a conversa que o primeiro acabou de deixar no modelo, entao o
IK2_PARK a descarta e o motor relê a conversa inteira (165-215K tokens, 5-7 min) e ainda gera uma resposta que
ninguem usa, com o outro agente esperando na fila.

Aqui o segundo pedido nem entra na fila: recebe na hora uma resposta vazia e valida (finish_reason "stop") e o
evento `dup_dropped` anota quem mandou cada um (porta e processo de origem), para descobrir se o par vem de dois
processos do opencode ou de um so. Por modelo, com `dup_guard: true` no config.yaml.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass

WINDOW_S = 0.25        # o par medido ficou em 15-50 ms; os passos seguidos de verdade ficam >= 1,4 s
_SS_USER = re.compile(r'users:\(\("([^"]*)",pid=(\d+)')


@dataclass
class _Seen:
    t: float
    msgs: int
    port: int | None


class DupGuard:
    """Guarda o ultimo pedido (com tools) de cada sessao e acusa o que chega logo depois com uma mensagem a menos."""

    def __init__(self, window_s: float = WINDOW_S, keep: int = 256):
        self.window_s = window_s
        self.keep = keep
        self.last: OrderedDict[str, _Seen] = OrderedDict()
        self.dropped = 0

    def check(self, sess: str, msgs: int, now: float, port: int | None = None) -> dict | None:
        """None se o pedido e um passo normal (ele vira a referencia da sessao); senao, o que se sabe do primeiro."""
        prev = self.last.get(sess)
        if prev is not None and 0.0 <= now - prev.t < self.window_s and msgs == prev.msgs - 1:
            self.dropped += 1                       # (a referencia continua sendo o primeiro pedido)
            return {"gap_ms": round((now - prev.t) * 1000.0, 1), "first_msgs": prev.msgs, "first_port": prev.port}
        self.last[sess] = _Seen(now, msgs, port)
        self.last.move_to_end(sess)
        while len(self.last) > self.keep:
            self.last.popitem(last=False)
        return None


def origin(port: int | None) -> dict:
    """Processo dono do lado cliente da conexao local `port` (pid, nome e pasta de trabalho); {} se nao der."""
    if not port:
        return {}
    ss = shutil.which("ss") or "/usr/bin/ss"
    try:
        out = subprocess.run([ss, "-tnpH", "state", "established", "sport", "=", f":{int(port)}"],
                             capture_output=True, text=True, timeout=1.5).stdout
        m = _SS_USER.search(out)
        if not m:
            return {}
        info = {"proc": m.group(1), "pid": int(m.group(2))}
        cwd = os.readlink(f"/proc/{info['pid']}/cwd")
        info["cwd"] = os.path.basename(cwd.rstrip("/")) or cwd
        return info
    except Exception:
        return {}


def empty_completion(model: str) -> dict:
    return {"id": f"chatcmpl-dup-{uuid.uuid4().hex[:12]}", "object": "chat.completion", "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": ""}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}


def empty_sse(model: str, include_usage: bool = False):
    """Resposta em stream vazia e valida: o papel do assistente, o fim com `stop` (e o uso, se o cliente pediu)."""
    base = {"id": f"chatcmpl-dup-{uuid.uuid4().hex[:12]}", "object": "chat.completion.chunk",
            "created": int(time.time()), "model": model}
    yield "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""},
                                                      "finish_reason": None}]}) + "\n\n"
    yield "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}) + "\n\n"
    if include_usage:
        yield "data: " + json.dumps({**base, "choices": [], "usage": {"prompt_tokens": 0, "completion_tokens": 0,
                                                                       "total_tokens": 0}}) + "\n\n"
    yield "data: [DONE]\n\n"
