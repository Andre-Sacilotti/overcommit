#!/usr/bin/env python3
"""gpu_watch: prova que so UM backend segura VRAM por vez.

Amostra `nvidia-smi --query-compute-apps` a cada --interval s. Cada processo com VRAM >= --min-mib e atribuido
ao backend (filho direto do agendador) de que descende; ignora processos de desktop. Se dois backends
distintos aparecem na mesma amostra, e violacao. Termina com SIGINT/SIGTERM e imprime o resumo
(codigo de saida 1 se houve violacao).

  python3 tools/gpu_watch.py --sched-pid <PID do scheduler.py> [--out gpu_watch.log]
"""
import argparse
import re
import signal
import subprocess
import sys
import time

import psutil

IGNORE = re.compile(r"firefox|chrome|chromium|Xorg|Xwayland|gnome-shell|mutter|plasmashell|kwin|electron|slack|discord")


def sample():
    r = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory",
                        "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=15)
    rows = []
    for line in r.stdout.splitlines():
        pid, _, rest = line.partition(",")
        name, _, mem = rest.rpartition(",")
        if pid.strip().isdigit() and mem.strip().isdigit():
            rows.append((int(pid), name.strip(), int(mem)))
    return rows


def backend_of(pid, sched_pid):
    """Filho direto do agendador de que `pid` descende (o proprio pid se ele for esse filho)."""
    try:
        chain = [psutil.Process(pid)] + psutil.Process(pid).parents()
    except psutil.Error:
        return None
    for p in chain:
        if p.ppid() == sched_pid:
            return p.pid
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sched-pid", type=int, required=True)
    ap.add_argument("--interval", type=float, default=0.5)
    ap.add_argument("--min-mib", type=int, default=300)
    ap.add_argument("--out", default="/dev/stdout")
    a = ap.parse_args()
    stop = False

    def on_sig(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, on_sig)
    signal.signal(signal.SIGTERM, on_sig)
    out = open(a.out, "w") if a.out != "/dev/stdout" else sys.stdout
    seen, violations, samples, last = {}, 0, 0, None
    while not stop:
        t = time.strftime("%T")
        groups = {}
        foreign = []
        for pid, name, mem in sample():
            if IGNORE.search(name) or mem < a.min_mib:
                continue
            b = backend_of(pid, a.sched_pid)
            if b is None:
                foreign.append(f"{pid}:{name[:30]}:{mem}MiB")
            else:
                groups[b] = groups.get(b, 0) + mem
        samples += 1
        for b in groups:
            try:
                seen.setdefault(b, psutil.Process(b).cmdline()[:3])
            except psutil.Error:
                pass
        state = (tuple(sorted(groups)), tuple(foreign))
        if len(groups) > 1:
            violations += 1
            print(f"{t} VIOLACAO: {len(groups)} backends com VRAM: {groups}", file=out, flush=True)
        elif state != last:
            desc = ", ".join(f"{b}({v}MiB)" for b, v in groups.items()) or "GPU livre"
            print(f"{t} {desc}" + (f"  [estranhos: {foreign}]" if foreign else ""), file=out, flush=True)
        last = state
        time.sleep(a.interval)
    print(f"resumo: {samples} amostras, {violations} violacoes, backends vistos: "
          f"{[(p, ' '.join(c)[:70]) for p, c in seen.items()]}", file=out, flush=True)
    sys.exit(1 if violations else 0)


if __name__ == "__main__":
    main()
