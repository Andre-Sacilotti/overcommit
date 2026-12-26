#!/usr/bin/env python3
"""Suite de testes AO VIVO do cache (KV + estado recorrente) do Inkling-2-Mini, contra o engine de verdade.

  cd ~/strata/orquestrator/tests/live_cache
  python3 run_live_cache.py --dry-run                  # so imprime o plano de cada cenario (nao envia nada)
  python3 run_live_cache.py --list                     # cenarios e criterios
  python3 run_live_cache.py --describe 4               # a docstring completa de um cenario
  python3 run_live_cache.py                            # roda 1..13 (14 so com --large), em serie
  python3 run_live_cache.py --only 4,5 --lines 170 --json /tmp/out.json
  python3 run_live_cache.py --sim legacy               # contra o MODELO OFFLINE da politica do motor (lc_sim.py)

ATENCAO: estes testes DESLOCAM conversas em cache dos agentes reais (o park guarda 4 conversas, o anel 8 snapshots):
o agente que voltar depois relê o prompt inteiro (minutos de GPU). Por isso a suite recusa rodar se o engine nao
estiver ocioso (--force ignora). Codigo de saida: 0 = tudo PASS/SKIP; 1 = algum FAIL/ERROR; 2 = recusou rodar.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lc_lib as L  # noqa: E402
import lc_scenarios as SC  # noqa: E402

WARNING = """\
==============================================================================================
 ATENCAO: estes testes DESLOCAM conversas em cache dos agentes REAIS do Inkling-2-Mini.
 Cada cenario cria conversas de teste (sessoes ses_lc*) e empurra as conversas guardadas
 (park de 4 slots, anel de 8 snapshots) para fora: o agente real que voltar depois vai ler
 o prompt inteiro a frio (ate 5-7 min de GPU a 200K). Rode so com o engine ocioso.
=============================================================================================="""


def parse_only(spec: str) -> list[int]:
    out: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out += list(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return sorted(set(out))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--only", help="cenarios a rodar, ex.: 4 ou 1,3,5-7 (padrao: todos; o 14 so com --large)")
    p.add_argument("--lines", type=int, default=170, help="linhas de preenchimento por conversa (~35 tokens cada; "
                   "170 ~ 6K tokens; precisa de >= IK2_PARK_MIN=4096 para entrar no park)")
    p.add_argument("--large", action="store_true", help="liga o cenario 14 (conversa de >= 100K tokens: minutos de leitura fria)")
    p.add_argument("--large-lines", type=int, default=3000, help="linhas do cenario 14 (3000 ~ 105K tokens)")
    p.add_argument("--json", metavar="ARQ", help="grava o resultado completo em JSON")
    p.add_argument("--force", action="store_true", help="roda mesmo com o engine ocupado/recente (deslocando conversas)")
    p.add_argument("--yes", action="store_true", help="nao espera os 8 s de arrependimento antes de comecar")
    p.add_argument("--dry-run", action="store_true", help="so imprime o plano de cada cenario; nada e enviado")
    p.add_argument("--list", action="store_true", help="lista os cenarios")
    p.add_argument("--describe", type=int, metavar="N", help="imprime a docstring do cenario N")
    p.add_argument("--pressure", type=int, default=2, help="cenario 11: conversas principais extras (fase de pressao; 0 = sem)")
    p.add_argument("--rounds", type=int, default=2, help="cenario 11: rodadas de M1,M2,B1,B2 (>= 2)")
    p.add_argument("--dup-gap-ms", type=float, default=25.0, help="cenario 13: ms entre o par (N, N-1) (15-50)")
    p.add_argument("--dup-force", action="store_true", help="cenario 13: roda mesmo com `dup_guard: false` no config.yaml")
    p.add_argument("--config", default=L.Env.config_path, help="config.yaml do orquestrador (so lido: dup_guard do cenario 13)")
    p.add_argument("--equiv-direct", action="store_true", help="cenario 12: fala direto com o wrapper :18111 (sem fila/orq.db)")
    p.add_argument("--stop-on-fail", action="store_true", help="para no primeiro cenario que falhar")
    p.add_argument("--model", default="Inkling-2-Mini (UD-Q4_K_XL)")
    p.add_argument("--orq-url", default="http://127.0.0.1:8080")
    p.add_argument("--engine-url", default="http://127.0.0.1:18111")
    p.add_argument("--db", default=L.Env.db_path)
    p.add_argument("--log", default=L.Env.log_path)
    p.add_argument("--events", default=L.Env.events_path)
    p.add_argument("--timeout", type=float, default=1800.0, help="timeout de cada pedido, em s")
    p.add_argument("--sim", metavar="PERFIL", nargs="?", const="ideal",
                   help="roda contra o MODELO OFFLINE da politica do motor (lc_sim.py; perfis ideal|legacy|corrupt), "
                        "nunca contra :8080/:18111")
    return p


def list_scenarios() -> None:
    for n in sorted(SC.SCENARIOS):
        s = SC.SCENARIOS[n]
        print(f"{n:>2}  {s.name}{'  [--large]' if s.large else ''}\n      {s.summary}")


def make_env(args: argparse.Namespace) -> L.Env:
    return L.Env(orq_url=args.orq_url, engine_url=args.engine_url, db_path=args.db, log_path=args.log,
                 events_path=args.events, model=args.model, timeout_s=args.timeout,
                 config_path=args.config)


def gate(client: L.Client, env: L.Env, args: argparse.Namespace) -> bool:
    """True = pode rodar. Recusa (sem --force) se o engine nao estiver ocioso."""
    print(WARNING)
    rep = L.idle_report(client.live(), client.db.last_ts(), time.time(), env.model)
    park = client.park()
    print("estado:", rep.info, "|", L.park_brief(park))
    if rep.ok:
        return True
    print("\nO ENGINE NAO ESTA OCIOSO:")
    for r in rep.reasons:
        print("  -", r)
    if args.force:
        print("--force: rodando mesmo assim (as conversas em cache dos agentes serao deslocadas).")
        return True
    print("Recusando rodar. Use --force para ignorar (e aceitar deslocar as conversas dos agentes).")
    return False


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.list:
        list_scenarios()
        return 0
    if args.describe is not None:
        s = SC.SCENARIOS.get(args.describe)
        if not s:
            print(f"cenario {args.describe} nao existe")
            return 2
        print(f"{s.num}. {s.name}\n\n{s.doc}")
        return 0
    wanted = parse_only(args.only) if args.only else sorted(SC.SCENARIOS)
    bad = [n for n in wanted if n not in SC.SCENARIOS]
    if bad:
        print(f"cenarios inexistentes: {bad}")
        return 2
    if not args.only and not args.large:
        wanted = [n for n in wanted if not SC.SCENARIOS[n].large]   # o 14 so com --large (ou --only 14 --large)
    env = make_env(args)
    sim = None
    if args.sim:
        import lc_sim
        sim = lc_sim.SimStack(profile=args.sim)
        sim.start()
        sim.apply(env)
        print(f"[sim] perfil {args.sim!r} em {env.orq_url} (modelo offline da politica do motor, NAO o engine)")
    client = L.Client(env)
    if not args.dry_run:
        if not sim:
            env.load_key()
            for what, path in (("orq.db", env.db_path), ("log do motor", env.log_path)):
                if not os.path.exists(path):
                    print(f"{what} nao existe: {path} (use --db/--log); sem ele nao ha como medir")
                    return 2
        if not gate(client, env, args):
            if sim:
                sim.stop()
            return 2
        if not (args.force or args.yes or sim):
            print("Comecando em 8 s (Ctrl-C cancela)...")
            time.sleep(8)
    run_id = L.new_run_id()
    print(f"\nrun_id={run_id} lines={args.lines} cenarios={wanted}{' (DRY-RUN)' if args.dry_run else ''}")
    results: list[L.ScenarioResult] = []
    t_start = time.time()
    try:
        for n in wanted:
            scn = SC.SCENARIOS[n]
            print(f"\n=== {n}. {scn.name} ===", flush=True)
            ctx = L.Ctx(env, args, client, n, scn.name, run_id, dry=args.dry_run,
                        out=lambda s: print(s, flush=True))
            if args.dry_run:
                print("   " + scn.summary)
            res = L.run_scenario(n, scn.name, scn.fn, ctx)
            results.append(res)
            print(f"   -> {res.status} ({res.secs:.0f} s)" + (f": {res.error}" if res.error else ""), flush=True)
            if args.stop_on_fail and res.status in ("FAIL", "ERROR"):
                break
    except KeyboardInterrupt:
        print("\ninterrompido (Ctrl-C): resultado parcial abaixo")
    finally:
        if sim:
            sim.stop()
    print("\n" + L.format_table(results))
    failed = [r for r in results if r.status in ("FAIL", "ERROR")]
    for r in failed:
        print("\n" + L.failure_detail(r))
    npass = sum(r.status == "PASS" for r in results)
    print(f"\nresumo: {npass} PASS, {len(failed)} FAIL/ERROR, {sum(r.status == 'SKIP' for r in results)} SKIP"
          f"{', ' + str(sum(r.status == 'DRY' for r in results)) + ' DRY' if args.dry_run else ''}"
          f" em {time.time() - t_start:.0f} s")
    if args.json:
        out = {"started": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t_start)), "run_id": run_id,
               "args": {k: v for k, v in vars(args).items()},
               "results": [r.to_json() for r in results],
               "summary": {"pass": npass, "fail": len(failed)}}
        with open(args.json, "w") as f:
            json.dump(out, f, indent=1, ensure_ascii=False)
        print(f"JSON em {args.json}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
