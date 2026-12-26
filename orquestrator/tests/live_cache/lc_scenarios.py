"""Os cenarios da suite AO VIVO do cache do Inkling-2-Mini (KV + estado recorrente).

Cada cenario e uma funcao `sNN(ctx)` com docstring estruturada (Testa / Por que / Esperado no engine corrigido /
Sintoma no engine atual / Criterio) e usa SO a API de lc_lib.Ctx: sessoes unicas (ctx.sess), pedidos (ctx.ask),
checagens numericas (ctx.check*). Com --dry-run o Ctx nao envia nada: o mesmo codigo imprime o plano.

Medidas (nao inventadas): linha da tabela `requests` do orq.db (prompt_tokens, cache_read_tokens, total_s, ttft_s,
status; "frio" = prompt - cache_read), linhas `park:` / `reading the prompt` / `done:` do Inkling-2-Mini.log e GET :18111/park.

ATENCAO: os cenarios DESLOCAM conversas em cache dos agentes reais (park de 4 conversas, anel de 8 snapshots).
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable

from lc_lib import (A, A_call, Cancel, Ctx, SkipScenario, T, U, config_dup_guard, conv_hash, events_since, filler, fmt_done, kinds,
                    park_engine, park_events, park_find, park_free_slots, reading_progress, written_lines)

F_CONT = 0.95    # continuacao "normal": quase tudo em cache
F_TAIL = 0.90    # retorno depois de divergencia na cauda / troca / cancelamento
MARK_GAP = 2048  # o motor tira um snapshot a cada 2048 tokens nos ultimos 12K de cada leitura (snap_mark)
COLD_MAX = MARK_GAP + 128   # sem snapshot exato (reenvio identico, /btw frio) a releitura custa no maximo um intervalo de marcos

CACHE_MIN_TOKENS = 4096   # IK2_PARK_MIN: conversa menor que isto nao entra no park


@dataclass
class Scn:
    num: int
    name: str
    fn: Callable[[Ctx], None]
    large: bool = False

    @property
    def doc(self) -> str:
        return (self.fn.__doc__ or "").strip()

    @property
    def summary(self) -> str:
        return self.doc.splitlines()[0] if self.doc else self.name


SCENARIOS: dict[int, Scn] = {}


def scenario(num: int, name: str, large: bool = False):
    def deco(fn):
        SCENARIOS[num] = Scn(num, name, fn, large)
        return fn
    return deco


# ------------------------------------------------------------------------------------------------ utilidades

class Conv:
    """Uma conversa que cresce de pedido em pedido (cada passo: historico anterior + resposta do modelo + pergunta nova)."""

    def __init__(self, ctx: Ctx, short: str, lines: int | None = None, parent: str | None = None):
        self.ctx, self.short, self.parent = ctx, short, parent
        self.sess = ctx.sess(short)
        self.msgs: list = []
        self.last = None
        self.n = 0
        self.base = U(ctx.big(lines) + "\nQuestion 1: reply with the single word OK.")

    @property
    def conv(self) -> int:
        return conv_hash(self.sess)

    def history(self) -> list:
        """Mensagens ate aqui + a resposta real do modelo (o que o opencode reenviaria)."""
        return self.msgs + [A(self.ctx.answer(self.last))] if self.last is not None else []

    def step(self, label: str, question: str | None = None, **kw):
        if self.n == 0:
            msgs = [self.base]
        else:
            q = question or f"Question {self.n + 1}: reply with the single word YES."
            msgs = self.history() + [U(q)]
        r = self.ctx.must(self.ctx.ask(label, self.sess, msgs, parent=self.parent, **kw))
        self.msgs, self.last, self.n = msgs, r, self.n + 1
        return r


def logs_of(*results) -> list[str]:
    out: list[str] = []
    for r in results:
        out += r.log
    return out


def warn_small(ctx: Ctx) -> None:
    if ctx.lines * 35 < CACHE_MIN_TOKENS + 400:
        ctx.note(f"--lines {ctx.lines} (~{ctx.lines * 35} tokens) fica abaixo de IK2_PARK_MIN={CACHE_MIN_TOKENS}: "
                 "os cenarios que dependem do park ficam sem sentido", static=True)


# ------------------------------------------------------------------------------------------------ 1

@scenario(1, "continuacao simples")
def s01(ctx: Ctx):
    """Continuacao simples (S1 -> S2 estende S1).

    Testa: um pedido que so ACRESCENTA mensagens ao anterior da mesma sessao (S2 = S1 + resposta + pergunta nova).
    Por que: e o caso de todo passo de um agente; se isso falha, nada mais importa.
    Esperado (engine corrigido): o motor volta ao snapshot do fim do prompt de S1 e so le o trecho novo:
      cache_read(S2) >= 95% do prompt de S1.
    Sintoma no engine atual: nenhum conhecido (cenario de controle); cache_read ~0 significaria que o anel/park
      perdeu a conversa logo depois de gerar a resposta.
    Criterio: cache_read(S2) >= 0.95 x prompt_tokens(S1).
    """
    warn_small(ctx)
    S = Conv(ctx, "S")
    r1 = S.step("S1 (frio, cria a conversa)")
    r2 = S.step("S2 (estende S1)")
    ctx.check_cache("S2 reusa o prompt de S1", r2, r1.prompt, F_CONT, "prompt de S1")


# ------------------------------------------------------------------------------------------------ 2

@scenario(2, "re-envio identico")
def s02(ctx: Ctx):
    """Re-envio identico (mesmos tokens de novo), a quente e depois de uma troca de sessao.

    Testa: o MESMO prompt mandado duas vezes (retry do opencode, duplicata com N mensagens, reconexao): (a) logo em
      seguida, com a conversa no modelo; (b) depois de outra sessao ter tomado o modelo (a conversa no park).
    Por que: o motor so aceita um snapshot em pos < ids.size() (precisa rodar >= 1 token para ter logits) e o
      historico `hist` ja tem os tokens GERADOS: o snapshot do fim do prompt (pos == ids.size()) nao serve para
      um prompt identico. Sem outro ponto de retorno o motor faz reset() e relê tudo (hipotese lida do codigo,
      a confirmar ao vivo).
    Esperado (engine corrigido): quase tudo em cache (>= 95%): ponto de retorno em len-1, ou os ultimos logits.
    Sintoma no engine atual: cache_read=0 (prompt inteiro lido de novo), a quente e/ou depois do park.
    Criterio: (a) cache_read >= 0.95 x prompt; (b) idem apos a troca de sessao.
    """
    warn_small(ctx)
    S = Conv(ctx, "S")
    T_ = Conv(ctx, "T")
    msgs = [S.base]
    ctx.must(ctx.ask("P (frio)", S.sess, msgs))
    r2 = ctx.must(ctx.ask("P de novo (identico, a quente)", S.sess, msgs))
    ctx.check_cold("(a) reenvio identico a quente", r2, COLD_MAX, "volta ao marco anterior: o snapshot do fim do prompt fica em pos == ids.size() e nao deixa token a rodar")
    T_.step("T1 (outra sessao, guarda S no park)")
    r3 = ctx.must(ctx.ask("P de novo (identico, do park)", S.sess, msgs))
    ctx.check_cold("(b) reenvio identico do park", r3, COLD_MAX, "idem, a partir da copia do park")


# ------------------------------------------------------------------------------------------------ 3

@scenario(3, "alternancia de duas sessoes")
def s03(ctx: Ctx):
    """Alternancia S, T, S, T, S (cada uma estendendo a propria conversa).

    Testa: dois agentes revezando no engine (o caso real: o motor e dos dois e fica ocioso ~70% do tempo).
    Por que: cada troca copia a conversa do modelo para o park e traz a outra de volta; tudo precisa voltar
      por copia, sem prefill, e sem o motor largar nada (`dropped`).
    Esperado (engine corrigido): cada retorno com cache_read >= 95% do prompt anterior da propria sessao; nenhuma
      linha `dropped ...` no log; no fim /park mostra S no modelo e T guardada.
    Sintoma no engine atual: nenhum conhecido; `dropped`/cache 0 apontariam o descarte indevido do 01/12.
    Criterio: S2 >= 95% de S1, T2 >= 95% de T1, S3 >= 95% de S2; zero `dropped`; S e T ainda guardadas em /park.
      (`gave up` e so informado: pode ser conversa alheia expulsa; o que vale e as NOSSAS ainda estarem em /park.)
    """
    warn_small(ctx)
    S, T_ = Conv(ctx, "S"), Conv(ctx, "T")
    s1 = S.step("S1 (frio)")
    t1 = T_.step("T1 (frio; S vai para o park)")
    s2 = S.step("S2 (volta do park)")
    t2 = T_.step("T2 (volta do park)")
    s3 = S.step("S3 (volta do park)")
    ctx.check_cache("S2 volta com o cache de S1", s2, s1.prompt, F_CONT, "prompt de S1")
    ctx.check_cache("T2 volta com o cache de T1", t2, t1.prompt, F_CONT, "prompt de T1")
    ctx.check_cache("S3 volta com o cache de S2", s3, s2.prompt, F_CONT, "prompt de S2")
    lg = logs_of(s1, t1, s2, t2, s3)
    drops = kinds(park_events(lg), "dropped_model", "dropped_parked")
    ctx.check("nenhum `dropped`", "0 linhas `dropped ...`", f"{len(drops)}", not drops)
    gave = kinds(park_events(lg), "gave_up")
    if gave:
        ctx.note(f"{len(gave)} `gave up` no periodo (conversa alheia/antiga expulsa por falta de slot): "
                 + "; ".join(e.raw[-70:] for e in gave[:2]))
    pk = s3.park_after
    fs, ft = park_find(pk, S.conv), park_find(pk, T_.conv)
    if not ctx.dry and park_engine(pk) is None:
        ctx.note("GET /park indisponivel (IK2_PARK desligado ou erro): checagem de presenca pulada")
    else:
        ctx.check("S e T ainda guardadas (/park)", "S no modelo e T em slot",
                  f"S={fs['where']}@{fs['pos']} T={ft['where']}@{ft['pos']}",
                  fs["where"] == "model" and ft["where"] in ("slot", "model"))


# ------------------------------------------------------------------------------------------------ 4

@scenario(4, "cauda apos troca do park (BUG)")
def s04(ctx: Ctx):
    """Divergencia na cauda DEPOIS de uma troca do park: S1, T1, S2 (estende), S3 (mesma contagem, cauda diferente).

    Testa: S2 traz S do park (copia de volta); S3 repete a contagem de mensagens de S2 e troca so a ultima mensagem
      (um retry/regeneracao, o /btw que termina em outras palavras, o passo repetido com outra cauda).
    Por que: depois da copia de volta o anel de snapshots foi esvaziado (park_in zera os snaps) e o unico ponto no
      anel e o fim do prompt de S2; S3 diverge ANTES dele, entao nao ha snapshot <= L e o motor faz reset(): relê a
      conversa inteira (1h45 de agente = 5-7 minutos de GPU parada).
    Esperado (engine corrigido): S3 volta a um ponto de retorno antes da divergencia (o ponto da copia de volta):
      cache_read(S3) >= 90% do prompt de S1.
    Sintoma no engine atual: cache_read(S3) = 0, prompt inteiro lido de novo (reproduzido por repro_tail.py).
    Criterio: cache_read(S2) >= 95% de S1 (pre-condicao: a copia de volta funcionou) e
      cache_read(S3) >= 90% do prompt de S1.
    """
    warn_small(ctx)
    S, T_ = Conv(ctx, "S"), Conv(ctx, "T")
    s1 = S.step("S1 (frio, cria a conversa)")
    T_.step("T1 (outra sessao, guarda S no park)")
    h = S.history()
    s2 = ctx.must(ctx.ask("S2 (estende S1: volta do park)", S.sess,
                          h + [U("Question 2: reply with the single word YES.")]))
    s3 = ctx.must(ctx.ask("S3 (mesma contagem, cauda diferente)", S.sess,
                          h + [U("Question 2 (rephrased by the operator, slightly longer): please reply with "
                                 "just the word YES now.")]))
    ctx.check_cache("pre: S2 voltou do park", s2, s1.prompt, F_CONT, "prompt de S1")
    ctx.check_cache("S3 (cauda diferente) reusa S1", s3, s1.prompt, F_TAIL, "prompt de S1")
    ev = park_events(logs_of(s2, s3))
    back = kinds(ev, "back_copy")
    ctx.note("linhas `back to the parked copy's point`: " + (back[0].raw[-100:] if back else "nenhuma")
             + " | `park: in`: " + ", ".join(f"{e.nums[1]}@{e.n}" for e in kinds(ev, "in")))


# ------------------------------------------------------------------------------------------------ 5

@scenario(5, "cauda sem troca (anel)")
def s05(ctx: Ctx):
    """Divergencia na cauda SEM troca de sessao: S1, S2 (estende), S3 (cauda diferente de S2).

    Testa: o anel de snapshots sozinho (sem park): S3 diverge no fim de S2 e deve voltar ao snapshot do fim de S1.
    Por que: controle do cenario 4: separa "o anel nao funciona" de "a copia de volta do park deixa o anel vazio".
    Esperado (engine corrigido): cache_read(S3) >= 90% do prompt de S1 (snapshot no fim do prompt de S1).
    Sintoma no engine atual: nenhum conhecido (controle: deve passar mesmo com o bug do cenario 4).
    Criterio: cache_read(S3) >= 0.90 x prompt_tokens(S1).
    """
    warn_small(ctx)
    S = Conv(ctx, "S")
    s1 = S.step("S1 (frio)")
    h = S.history()
    ctx.must(ctx.ask("S2 (estende S1)", S.sess, h + [U("Question 2: reply with the single word YES.")]))
    s3 = ctx.must(ctx.ask("S3 (cauda diferente de S2)", S.sess,
                          h + [U("Question 2 (rephrased by the operator, slightly longer): please reply with "
                                 "just the word YES now.")]))
    ctx.check_cache("S3 reusa o prompt de S1", s3, s1.prompt, F_TAIL, "prompt de S1")


# ------------------------------------------------------------------------------------------------ 6

@scenario(6, "pedido stale (duplicata do opencode)")
def s06(ctx: Ctx):
    """Pedido "stale": depois do passo N chega um prefixo da conversa (N-1 mensagens, >= 3K tokens a menos).

    Testa: o fluxo real do opencode (assistente com tool_call -> resultado da ferramenta): passo N termina com a
      saida de uma ferramenta de >= 3K tokens; 1,2 s depois chega um pedido com N-1 mensagens (a "duplicata"
      que o dup_guard nao pega por vir depois da janela de 250 ms); depois vem o passo seguinte de verdade (N+2).
    Por que: em 01/12 esse pedido fazia o IK2_PARK DESCARTAR a conversa viva (165-221K) e o motor relia tudo
      (5-7 min); a regra nova so descarta quando o pedido traz >= park_win (2048) tokens novos.
    Esperado (engine corrigido): log `kept the conversation in the model ...` no pedido stale, NENHUM `dropped`, e
      o passo N+2 volta com cache_read >= 90% do prompt do passo N.
    Sintoma no engine atual (antes do conserto): `dropped the conversation in the model` no stale e N+2 com
      cache_read ~0.
    Criterio: `kept` presente e `dropped*` ausente no stale; passo N+2 com cache_read >= 0.90 x prompt(N).
    """
    warn_small(ctx)
    S = ctx.sess("S")
    ltool = max(110, ctx.lines // 2)     # ~3.9K tokens por resultado de ferramenta (>= 3K de diferenca para o stale)
    u1 = U(ctx.big() + "\nYou are inspecting files. After each file reply OK.")
    res1, res2 = filler(ctx.tag(), ltool), filler(ctx.tag(), ltool)
    ctx.must(ctx.ask("A (usuario, frio)", S, [u1]))
    ctx.must(ctx.ask("B (+tool 1)", S, [u1, A_call(1), T(1, res1)]))
    n_msgs = [u1, A_call(1), T(1, res1), A_call(2), T(2, res2)]
    rn = ctx.must(ctx.ask("N (+tool 2: passo real)", S, n_msgs))
    ctx.sleep(1.2)
    rs = ctx.must(ctx.ask("stale (N-1 mensagens)", S, n_msgs[:-1]))
    ctx.check("pre: stale >= 3K tokens menor que N", ">= 3000 tokens a menos",
              f"{rn.prompt - rs.prompt}", ctx.dry or rn.prompt - rs.prompt >= 3000)
    ev = park_events(rs.log)
    ctx.check_log("stale: `kept the conversation in the model`", rs.log, "kept", True)
    drops = kinds(ev, "dropped_model", "dropped_parked")
    ctx.check("stale: nenhum `dropped`", "0 linhas `dropped ...`", f"{len(drops)}", not drops)
    n2 = ctx.must(ctx.ask("N+2 (passo seguinte real)", S, n_msgs + [A_call(3), T(3, filler(ctx.tag(), 6))]))
    ctx.check_cache("N+2 volta com o cache do passo N", n2, rn.prompt, F_TAIL, "prompt do passo N")


# ------------------------------------------------------------------------------------------------ 7

def _btw(ctx: Ctx, mode: str) -> None:
    """mode: hot (conversa no modelo), park (outra sessao no meio), cold (sessao fria: o /btw e o 1o pedido)."""
    short = {"hot": "Bh", "park": "Bp", "cold": "Bc"}[mode]
    S = Conv(ctx, short)
    ref = None
    if mode == "cold":
        hist = [S.base, A("OK")]
    else:
        r1 = S.step(f"[{mode}] S1 (frio)")
        ref = r1.prompt
        hist = S.history()
        if mode == "park":
            Conv(ctx, "Tp").step(f"[{mode}] T1 (outra sessao: S vai para o park)")
    btw = ctx.must(ctx.ask(f"[{mode}] /btw (stream, sem max_tokens)", S.sess,
                           hist + [U("btw: quick side question, what is 2 plus 2? reply with just the number.")],
                           stream=True, max_tokens=None))
    if ref is not None:
        ctx.check_cache(f"[{mode}] o /btw reusa a conversa", btw, ref, F_TAIL, "prompt de S1")
    real = ctx.must(ctx.ask(f"[{mode}] passo real (OUTRA mensagem)", S.sess,
                            hist + [U("Question 3 (the real next step): reply with the single word YES.")]))
    if ref is not None:
        ctx.check_cache(f"[{mode}] passo real depois do /btw", real, ref, F_TAIL, "prompt de S1")
    else:   # cold: o /btw leu tudo a frio; so ha marcos de 2048 em 2048 antes da divergencia
        ctx.check_cold(f"[{mode}] passo real depois do /btw", real, COLD_MAX, "volta ao marco anterior a divergencia")


@scenario(7, "/btw")
def s07(ctx: Ctx):
    """/btw: historico + 1 mensagem de usuario nova (sem o assistente), stream, sem max_tokens; depois o passo real.

    Testa: o que o opencode faz no /btw (pedido paralelo de uma pergunta lateral: com tools e cabecalho de sessao,
      em stream, SEM max_tokens) seguido do passo real do agente (mesmo historico + OUTRA mensagem). Tres
      variantes, cada uma com sessoes novas: (hot) conversa no modelo; (park) outra sessao tomou o modelo antes
      do /btw; (cold) o /btw e o primeiro pedido da sessao no engine (historico lido a frio pelo /btw).
    Por que: o /btw diverge do passo real na cauda; se o motor perde o ponto de retorno (ou descarta a conversa)
      o passo real relê tudo.
    Esperado (engine corrigido): hot/park: o passo real volta com cache_read >= 90% do prompt anterior ao /btw.
      cold: o passo real reusa >= 90% do prompt do /btw (so a pergunta lateral difere): exige um ponto de
      retorno ANTES da pergunta no meio da leitura fria (snapshot so no fim do prompt nao serve).
    Sintoma no engine atual: park: cache 0 (mesmo bug do cenario 4: o anel fica vazio depois da copia de volta);
      cold: provavel cache 0 (hipotese: so ha snapshot no fim do prompt do /btw, que fica depois da divergencia).
    Criterio: (hot) (park) (cold): cache_read(passo real) >= 0.90 x prompt de referencia (S1; no cold, o /btw);
      e nas variantes hot/park o proprio /btw reusa >= 90% de S1.
    """
    warn_small(ctx)
    for mode in ("hot", "park", "cold"):
        _btw(ctx, mode)


# ------------------------------------------------------------------------------------------------ 8

@scenario(8, "compactacao")
def s08(ctx: Ctx):
    """Compactacao: a MESMA sessao manda um prompt totalmente novo (>= 2048 tokens novos).

    Testa: (a) a conversa antiga esta no modelo; (b) a conversa antiga esta no park (outra sessao no meio). Em
      ambos a sessao abandona a conversa (o opencode compacta ~a cada 1h45: 225K -> 53K) e segue com uma nova.
    Por que: a conversa morta nao pode ser copiada (RAM) nem gravada no disco (~4 GB de NVMe a toa por compactacao);
      a nova precisa ficar em cache para o passo seguinte.
    Esperado (engine corrigido): (a) `dropped the conversation in the model`, nenhuma linha `written` no pedido;
      (b) `dropped a parked conversation`; depois o passo seguinte da conversa nova com cache_read >= 95% do
      prompt da nova; /park nao guarda mais a conversa velha da sessao.
    Sintoma no engine atual: sem `dropped` o motor copia a conversa morta (e, com pouca RAM, a grava no disco).
    Criterio: log `dropped...` presente, (a) sem `written`, (b) /park sem slot da sessao com a conversa velha,
      e passo seguinte com cache >= 95% (C2 vs prompt de C1).
    """
    warn_small(ctx)
    # (a) conversa velha no modelo
    S = Conv(ctx, "Sa")
    S.step("[a] S1 (frio)")
    S.step("[a] S2 (estende)")
    c1 = U(ctx.big() + "\nQuestion 1: reply with the single word OK.")
    rc1 = ctx.must(ctx.ask("[a] C1 (prompt novo, mesma sessao)", S.sess, [c1]))
    ctx.check_log("[a] `dropped the conversation in the model`", rc1.log, "dropped_model", True)
    w = written_lines(rc1.log)
    ctx.check("[a] nenhuma gravacao em disco", "nenhuma linha `written`", f"{len(w)}: " + ("; ".join(w[:2]) if w else "-"), not w)
    rc2 = ctx.must(ctx.ask("[a] C2 (estende C1)", S.sess, [c1, A(ctx.answer(rc1)), U("Question 2: reply with the single word YES.")]))
    ctx.check_cache("[a] C2 com cache", rc2, rc1.prompt, F_CONT, "prompt de C1")
    f = park_find(rc2.park_after, S.conv)
    ctx.check("[a] /park sem copia da conversa velha", "0 slots da sessao",
              f"{len(f['slots'])} slot(s)", ctx.dry or not f["slots"])
    # (b) conversa velha no park
    Sb, Tb = Conv(ctx, "Sb"), Conv(ctx, "Tb")
    Sb.step("[b] S1 (frio)")
    Sb.step("[b] S2 (estende)")
    Tb.step("[b] T1 (outra sessao: a conversa de S vai para o park)")
    d1 = U(ctx.big() + "\nQuestion 1: reply with the single word OK.")
    rd1 = ctx.must(ctx.ask("[b] C1 (prompt novo, mesma sessao)", Sb.sess, [d1]))
    ctx.check_log("[b] `dropped a parked conversation`", rd1.log, "dropped_parked", True)
    rd2 = ctx.must(ctx.ask("[b] C2 (estende C1)", Sb.sess, [d1, A(ctx.answer(rd1)), U("Question 2: reply with the single word YES.")]))
    ctx.check_cache("[b] C2 com cache", rd2, rd1.prompt, F_CONT, "prompt de C1")
    f = park_find(rd2.park_after, Sb.conv)
    ctx.check("[b] /park sem copia da conversa velha", "0 slots da sessao", f"{len(f['slots'])} slot(s)",
              ctx.dry or not f["slots"])


# ------------------------------------------------------------------------------------------------ 9

def _cancel_prefill(ctx: Ctx, mode: str):
    """mode: new (prompt novo da mesma sessao = compactacao cancelada), ext (a mesma conversa estendida por um bloco
    grande), other (prompt grande de OUTRA sessao)."""
    short = {"new": "Cn", "ext": "Ce", "other": "Co"}[mode]
    S = Conv(ctx, short)
    r1 = S.step(f"[{mode}] S1 (frio)")
    h = S.history()
    big = ctx.big(2 * ctx.lines)
    if mode == "new":
        sess, msgs = S.sess, [U(big + "\nQuestion 1: reply with the single word OK.")]
    elif mode == "ext":
        sess, msgs = S.sess, h + [U(big + "\nQuestion 2: reply with the single word YES.")]
    else:
        sess, msgs = ctx.sess(short + "T"), [U(big + "\nQuestion 1: reply with the single word OK.")]
    rc = ctx.ask(f"[{mode}] CANCELADO durante o prefill", sess, msgs, stream=True, max_tokens=8,
                 cancel=Cancel("prefill", min_read=1, timeout_s=90.0))
    prog = reading_progress(rc.log)
    ev = park_events(rc.log)
    ctx.note(f"[{mode}] cancelamento {rc.cancel_note or '(nao cancelou)'}; leitura vista: "
             + (", ".join(f"{a}/{b}" for a, b in prog[-3:]) if prog else "nenhuma")
             + f"; done: {fmt_done(rc.log)}; eventos: "
             + (", ".join(f"{e.kind}:{e.n}" for e in ev) or "nenhum"))
    rr = ctx.must(ctx.ask(f"[{mode}] retoma a conversa anterior", S.sess, h + [U("Question 3: reply with the single word YES.")]))
    if mode == "new":   # POR DESENHO: um prompt novo da mesma sessao (>= 2048 tokens novos) e uma compactacao; a conversa
        #                 velha e descartada ao receber o pedido (sem copia, para nao gravar ~4 GB mortos), entao cancelar
        #                 a compactacao nao a traz de volta.
        ctx.check("[new] POR DESENHO: a conversa velha foi descartada pelo prompt novo", "evento dropped_model e retomada fria",
                  f"dropped_model={'sim' if any(e.kind == 'dropped_model' for e in ev) else 'nao'} cache={rr.cache}",
                  ctx.dry or (any(e.kind == "dropped_model" for e in ev) and rr.cache <= 0.05 * r1.prompt))
    else:
        ctx.check_cache(f"[{mode}] retomada depois do cancelamento", rr, r1.prompt, F_TAIL, "prompt de S1")
    ctx.note(f"[{mode}] comportamento observado: retomada cache={rr.cache} de {r1.prompt}")


@scenario(9, "cancelamento durante a leitura do prompt")
def s09(ctx: Ctx):
    """Cancelamento DURANTE A LEITURA do prompt (stream; a conexao e fechada no meio do prefill).

    Testa: o usuario aperta ESC enquanto o motor ainda le um prompt grande da mesma sessao e retoma a conversa
      anterior. Tres variantes, cada uma com sessao nova: (new) prompt NOVO da mesma sessao (uma compactacao
      cancelada; a regra do conv= ja descartou a conversa velha ao receber o pedido); (ext) a mesma conversa
      estendida por um bloco grande; (other) prompt grande de OUTRA sessao (a conversa velha esta no park).
    Por que: o ramo `cancelled` do motor faz reset() (apaga o que esta no modelo) e uma conversa so no modelo
      (sem copia no park) se perde; o cancelamento e frequente (ESC, timeout do cliente).
    Esperado (engine corrigido): voltar ao estado de antes do pedido (ou ao ponto de retorno): a retomada
      volta com cache_read >= 90% do prompt anterior em (ext) e (other); em (new) a conversa velha ja foi
      descartada POR DESENHO (compactacao): a retomada e fria e o evento `dropped the conversation in the model` aparece.
    Sintoma no engine atual: (new) e (ext): cache 0 (reset(); a conversa so existia no modelo; no (new) ainda foi
      descartada no inicio); (other): deve passar (a conversa velha esta no park).
    Criterio: (ext) (other): retomada com cache_read >= 0.90 x prompt do passo anterior; (new): evento dropped_model
      e retomada fria (regra de descarte, nao um erro). O ramo `cancelled` do motor agora guarda o progresso ate a
      ultima passada concluida (pp_done) em vez de reset(). O comportamento
      observado (X de Y tokens lidos no cancelamento, eventos do log) vai nas notas.
    """
    warn_small(ctx)
    for mode in ("new", "ext", "other"):
        _cancel_prefill(ctx, mode)


# ------------------------------------------------------------------------------------------------ 10

@scenario(10, "cancelamento durante a geracao")
def s10(ctx: Ctx):
    """Cancelamento DURANTE A GERACAO (stream; fecha a conexao depois dos primeiros pedacos de saida).

    Testa: o usuario interrompe uma resposta longa no meio. O proximo pedido (com a resposta parcial no historico,
      como o opencode regrava, e depois um pedido sem ela) deve achar a conversa em cache.
    Por que: no cancelamento da geracao o motor NAO faz reset() (diferente do prefill); a conversa tem de ficar.
    Esperado (engine corrigido): conversa em cache: o pedido seguinte volta com cache_read >= 95% do prompt do
      pedido cancelado (S1 + pergunta); depois um pedido sem o turno cancelado volta com >= 95% de S1.
    Sintoma no engine atual: nenhum conhecido (cache ~0 = o cancelamento apagou o estado).
    Criterio: R2 (com o texto parcial) >= 0.95 x prompt do cancelado; R (sem ele) >= 0.95 x prompt de S1.
    """
    warn_small(ctx)
    S = Conv(ctx, "S")
    r1 = S.step("S1 (frio)")
    h = S.history()
    ask_long = U("Count from 1 to 400, one number per line, nothing else.")
    g = ctx.ask("G (stream, cancelada na geracao)", S.sess, h + [ask_long], stream=True, max_tokens=800,
                cancel=Cancel("generation", min_chunks=12))
    ctx.note("cancelamento " + (g.cancel_note or "(nao cancelou)") + "; done: " + fmt_done(g.log))
    pg = g.prompt or r1.prompt
    partial = (g.text or "").strip() or "1"
    r2 = ctx.must(ctx.ask("R2 (historico + texto parcial)", S.sess,
                          h + [ask_long, A(partial), U("Question 4: reply with the single word YES.")]))
    ctx.check_cache("R2 reusa o prompt do pedido cancelado", r2, pg, F_CONT, "prompt do cancelado")
    r3 = ctx.must(ctx.ask("R (sem o turno cancelado)", S.sess, h + [U("Question 3: reply with the single word YES.")]))
    ctx.check_cache("R (sem o cancelado) reusa S1", r3, r1.prompt, F_CONT, "prompt de S1")


# ------------------------------------------------------------------------------------------------ 11

@scenario(11, "subagente e pressao")
def s11(ctx: Ctx):
    """Subagentes (x-opencode-parent-session-id): nunca em disco, saem primeiro, ninguem perde cache enquanto couber.

    Testa: 2 sessoes principais (M1, M2) e 2 subagentes (B1, B2) alternando M1, M2, B1, B2 por --rounds rodadas
      (fase A); depois --pressure K sessoes principais extras (X1..XK) para faltar lugar (fase B) e a volta de
      M1, M2 (e B1, B2).
    Por que: a politica do patch IK2_PARK por sessao: subagente so em RAM fixada, e o primeiro a ser expulso
      (por slot ou por espaco) e nunca empurra uma conversa principal para fora.
    Esperado (engine corrigido): fase A: toda volta com cache_read >= 90% (subagentes so se o park tinha >= 3 slots
      livres no inicio; se nao, e pressao alheia: so nota) e /park mostra os slots dos subs com disk=0 e wr_b=0;
      fase B: M1 e M2 voltam com >= 90% e o log mostra `gave up a parked subagent's conversation`.
    Sintoma no engine atual: nenhum conhecido; sub em disco (disk=1/wr_b>0), `gave up a parked conversation` de uma
      principal nossa ou cache perdido de M1/M2 violariam a politica.
    Criterio: ver Esperado (checagens individuais na tabela).
    """
    warn_small(ctx)
    K = int(getattr(ctx.args, "pressure", 2))
    rounds = max(2, int(getattr(ctx.args, "rounds", 2)))
    free0 = park_free_slots(ctx.park())
    fits = free0 is None or free0 >= 3
    if not fits:
        ctx.note(f"o park comecou com {free0} slot(s) livre(s) (< 3): conversas alheias/antigas ocupam lugar; "
                 "a perda de cache dos SUBAGENTES na fase A e pressao, nao falha (so as principais sao checadas)")
    M1, M2 = Conv(ctx, "M1"), Conv(ctx, "M2")
    B1 = Conv(ctx, "B1", parent=M1.sess)
    B2 = Conv(ctx, "B2", parent=M2.sess)
    snaps = []
    for k in range(1, rounds + 1):
        for c in (M1, M2, B1, B2):
            prev = c.last.prompt if c.last else 0
            r = c.step(f"{c.short} rodada {k}")
            snaps.append(r.park_after)
            if k > 1 and prev:
                if c.parent and not fits:
                    ctx.note(f"{c.short} rodada {k}: cache={r.cache} de {prev} (nao checado: park sem folga)")
                    continue
                ctx.check_cache(f"{c.short} volta (rodada {k})", r, prev, F_TAIL, f"prompt anterior de {c.short}")
    bad = []
    for js in snaps:
        for c in (B1, B2):
            f = park_find(js, c.conv)
            if f["disk"] or f["wr_b"]:
                bad.append(f"{c.short}: disk={f['disk']} wr_b={f['wr_b']}")
    ctx.check("subagente nunca grava em disco", "disk=0 e wr_b=0 em todo /park", "ok" if not bad else "; ".join(bad[:2]),
              not bad)
    if K > 0:
        eng = park_engine(snaps[-1] if snaps else None) or {}
        subs_parked = sum(1 for sl in (eng.get("slots") or []) if sl.get("used") and sl.get("sub"))
        lg: list[str] = []
        for i in range(K):
            X = Conv(ctx, f"X{i + 1}")
            lg += X.step(f"{X.short} (principal extra: pressao)").log
        for c in (M1, M2):
            prev = c.last.prompt
            r = c.step(f"{c.short} volta apos a pressao")
            lg += r.log
            ctx.check_cache(f"{c.short} NAO perde cache sob pressao", r, prev, F_TAIL, f"prompt anterior de {c.short}")
        for c in (B1, B2):
            prev = c.last.prompt
            r = c.step(f"{c.short} volta apos a pressao (informativo)")
            lg += r.log
            ctx.note(f"{c.short}: cache={r.cache} de {prev} (frio = foi o primeiro a sair)")
        gave = kinds(park_events(lg), "gave_up")
        if subs_parked >= 1 and K >= 2:
            ctx.check("o subagente sai primeiro", "1o `gave up` da pressao e de um subagente (havia sub guardado)",
                      (gave[0].raw[-80:] if gave else "nenhum `gave up`"), bool(gave) and "subagent" in gave[0].raw)
        else:
            ctx.note(f"'o subagente sai primeiro' nao avaliavel: {subs_parked} sub(s) guardado(s) antes da pressao, "
                     f"--pressure {K}; {len(gave)} `gave up` (sub foi barrado na entrada: o park estava cheio de principais)")


# ------------------------------------------------------------------------------------------------ 12

def _calls_key(calls) -> str:
    import json
    return json.dumps([{"name": (c.get("function") or {}).get("name"), "arguments": (c.get("function") or {}).get("arguments")}
                       for c in calls or []], sort_keys=True)


@scenario(12, "equivalencia de saida (corrupcao silenciosa)")
def s12(ctx: Ctx):
    """Equivalencia: decodificacao gulosa do MESMO prompt P (a) a frio e (b) depois de restaurar de park/snapshot.

    Testa: P = [texto longo, "OK", "copie estas 3 linhas do texto"] (a resposta e uma copia: distribuicao muito
      concentrada, robusta a ruido numerico; as 3 linhas vem do comeco, do meio e do fim do texto, entao um KV
      corrompido em qualquer trecho mudaria a saida). (a) P a frio numa sessao nova. (b) outra sessao com o MESMO
      texto: B1 (prefixo, frio), T1 (outra sessao: guarda B no park), B2 (estende: volta do park), B3 = P (cauda
      diferente de B2: ponto de retorno do anel/copia). A saida de B3 tem de ser IGUAL a de (a).
    Por que: copiar KV/estado recorrente entre GPU e RAM/disco e voltar a um snapshot pode corromper em silencio;
      o modelo continua respondendo, so que errado.
    Esperado (engine corrigido): textos identicos (temperature 0). Tambem: o caminho de restauracao precisa ter sido
      de fato exercitado (cache de B2 e B3 >= 90% do prefixo), senao o teste seria vacuo; e um B4 (P de novo) repete B3.
    Sintoma no engine atual: com o bug do cenario 4 B3 le tudo de novo (cache 0) => teste vacuo (reportado, FAIL);
      uma diferenca de texto = FAIL GRAVE (corrupcao).
    Criterio: texto(a) == texto(B3) e chamadas de ferramenta iguais; cache(B2),cache(B3) >= 90% do prefixo;
      texto(B4) == texto(B3) (garante que temperature 0 foi honrado). Obs.: o orquestrador nao impoe `sampling:` ao
      Inkling-2-Mini (config.yaml) e o wrapper deixa o temperature=0 do pedido vencer o default 1.0 do json; com
      --equiv-direct o cenario fala direto com :18111 (sem fila/dup_guard/orq.db: cache vem do `usage`).
    Limite: o prefill em pedacos diferentes (P de uma vez vs. B1 + o resto) nao e bit a bit igual; por isso a tarefa
      e uma copia (alto contraste de logits). Uma diferenca por ruido numerico (e nao por corrupcao) so se
      distingue com um controle "a frio duas vezes", impossivel com o mesmo texto (o cache atrapalha): a mensagem
      do FAIL traz o primeiro caractere divergente para analise manual.
    """
    import json as _json
    warn_small(ctx)
    L = max(ctx.lines, 20)
    direct = bool(getattr(ctx.args, "equiv_direct", False))
    kw = {"base_url": ctx.env.engine_url, "use_db": False} if direct else {}
    tagE = ctx.tag()
    big = filler(tagE, L)
    idx = [3, L // 2, L - 4]
    u1 = U(big + "\nQuestion 1: reply with the single word OK.")
    q = U("Do not call any tool. Copy these three lines from the records above exactly as written, one per line, "
          f"nothing else: Record {idx[0]:04d}, Record {idx[1]:04d}, Record {idx[2]:04d}.")
    msgs_p = [u1, A("OK"), q]
    max_new = 3 * 48 + 24
    R, B, T_ = ctx.sess("R"), ctx.sess("B"), ctx.sess("T")
    ra = ctx.must(ctx.ask("(a) P a frio (referencia)", R, msgs_p, temperature=0, max_tokens=max_new, **kw))
    b1 = ctx.must(ctx.ask("(b) B1 prefixo (frio)", B, [u1], **kw))
    ctx.must(ctx.ask("(b) T1 outra sessao (B vai para o park)", T_, [U(filler(ctx.tag(), L) + "\nQuestion 1: reply with the single word OK.")], **kw))
    b2 = ctx.must(ctx.ask("(b) B2 (estende B1: volta do park)", B, [u1, A("OK"), U("Question 2: reply with the single word YES.")], **kw))
    b3 = ctx.must(ctx.ask("(b) B3 = P (cauda diferente de B2)", B, msgs_p, temperature=0, max_tokens=max_new, **kw))
    b4 = ctx.must(ctx.ask("(b) B4 = P de novo (controle guloso)", B, msgs_p, temperature=0, max_tokens=max_new, **kw))
    ctx.check_cache("caminho de restauracao exercitado (B2)", b2, b1.prompt, F_TAIL, "prefixo B1")
    ctx.check_cache("caminho de restauracao exercitado (B3)", b3, b1.prompt, F_TAIL, "prefixo B1")

    def same(x, y) -> tuple[bool, str]:
        if (x.signature or "") == (y.signature or ""):
            return True, f"{len(x.signature or '')} chars iguais"
        a, b = x.signature or "", y.signature or ""
        i = next((k for k in range(min(len(a), len(b))) if a[k] != b[k]), min(len(a), len(b)))
        return False, f"difere no char {i}: {a[i:i + 30]!r} vs {b[i:i + 30]!r}"

    ok4, m4 = same(b3, b4)
    ctx.check("controle guloso: B4 repete B3", "texto(B4) == texto(B3)", m4, ctx.dry or ok4)
    ok, m = same(ra, b3)
    ctx.check("saida de (b) == saida de (a)", "texto identico (guloso)", m, ctx.dry or ok, grave=True)
    ctx.check("(a) produziu saida", "saida nao vazia (texto, raciocinio ou tool call)", f"{len(ra.signature or '')} chars",
              ctx.dry or bool((ra.signature or "").replace("|", "").replace("[]", "").strip()))
    ctx.note("saida(a): " + _json.dumps((ra.signature or "")[:120]))


# ------------------------------------------------------------------------------------------------ 13

@scenario(13, "guarda de duplicata")
def s13(ctx: Ctx):
    """Guarda de duplicata (orq/dupguard.py): par (N, N-1 mensagens) com 15-50 ms entre eles na mesma sessao.

    Testa: dois pedidos simultaneos da mesma sessao (com tools): o passo N (3 mensagens) e, --dup-gap-ms (25 ms)
      depois, o N-1 (2 mensagens, parametros iguais); depois o passo seguinte de verdade (>= 1 s depois).
    Por que: o opencode 2.4.2 manda essa duplicata; sem o guarda ela entra na fila e o motor faz trabalho inutil
      (ou descarta a conversa viva).
    Pre-condicao: `dup_guard: true` no config.yaml (lido por --config) E o orquestrador reiniciado depois. Em 01/12 ~18:5x
      o guarda foi DESLIGADO (a resposta vazia provocou um 3o pedido; o conserto na origem e
      compaction.background=false no opencode.json): com `dup_guard: false` o cenario e PULADO (SKIP), a menos que
      se passe --dup-force (entao o 2o pedido entra na fila e o cenario FALHA por design).
    Esperado: o segundo volta em < 0,5 s com o cabecalho `X-Orq-Dup-Dropped: 1` e resposta vazia, SEM linha no orq.db
      e sem tocar no motor; o primeiro termina normal (HTTP 200, saida nao vazia, uma linha no orq.db); o passo
      seguinte NAO e descartado.
    Sintoma no engine/orquestrador atual: o segundo demora (entra na fila) e/ou sem o cabecalho = guarda desligado
      (`dup_guard: true` so vale depois de reiniciar o orquestrador) ou janela errada.
    Criterio: cabecalho presente, < 0,5 s, uso 0, 1 linha no orq.db (do primeiro), primeiro 200 com saida, o
      evento `dup_dropped` com gap_ms medido pelo orquestrador (informado), terceiro sem cabecalho.
    """
    gd = config_dup_guard(ctx.env.config_path, ctx.env.model)
    if gd is False and not getattr(ctx.args, "dup_force", False):
        if not ctx.dry:
            raise SkipScenario(f"`dup_guard: false` para {ctx.env.model} em {ctx.env.config_path} (desligado em 01/12); "
                               "--dup-force roda mesmo assim")
    ctx.note(f"config.yaml: dup_guard={gd} para {ctx.env.model} (so vale depois de reiniciar o orquestrador)", static=True)
    S = ctx.sess("D")
    lines = max(30, ctx.lines // 4)           # prompt pequeno: o que se testa e o guarda, nao o prefill
    u1 = U(filler(ctx.tag(), lines) + "\nQuestion 1: reply with the single word OK.")
    n_msgs = [u1, A("OK"), U("Question 2: reply with the single word YES.")]
    n1_msgs = n_msgs[:-1]
    gap = float(getattr(ctx.args, "dup_gap_ms", 25.0)) / 1000.0
    rows: list = []
    evs: list = []
    if ctx.dry:
        r1 = ctx.ask("N (primeiro)", S, n_msgs)
        r2 = ctx.ask(f"N-1 (+{gap * 1000:.0f} ms)", S, n1_msgs)
    else:
        ctx.pause_guard()
        mark_ev = _events_mark(ctx)
        t_rows = time.time()
        box: dict = {}

        def first():
            box["r"] = ctx.client.ask("N (primeiro)", S, n_msgs)

        th = threading.Thread(target=first)
        th.start()
        time.sleep(gap)
        r2 = ctx.client.ask(f"N-1 (+{gap * 1000:.0f} ms)", S, n1_msgs, expect_row=False, use_db=False)
        th.join(timeout=ctx.env.timeout_s)
        r1 = box.get("r")
        if r1 is None:
            raise RuntimeError("o primeiro pedido nao terminou")
        ctx.record(r1)
        ctx.record(r2)
        rows = ctx.client.db.rows_since(t_rows, ctx.env.model)
        evs = events_since(ctx.env.events_path, mark_ev, "dup_dropped")
    ctx.check("segundo: cabecalho X-Orq-Dup-Dropped", "X-Orq-Dup-Dropped: 1", f"{r2.headers.get('x-orq-dup-dropped')!r} (HTTP {r2.http_status})",
              r2.dup_dropped)
    ctx.check("segundo: resposta rapida", "< 0,5 s", f"{r2.elapsed * 1000:.0f} ms", r2.elapsed < 0.5)
    ctx.check("segundo: resposta vazia", "usage.prompt_tokens == 0 e sem texto",
              f"prompt={r2.usage.get('prompt_tokens')} texto={len(r2.text or '')} chars",
              (r2.usage.get("prompt_tokens") or 0) == 0 and not (r2.text or "").strip())
    ctx.check("primeiro nao afetado", "HTTP 200 e saida (texto ou tool_call)",
              f"HTTP {r1.http_status} finish={r1.finish} texto={len(r1.text or '')} chars calls={r1.has_tool_calls} err={r1.error or '-'}",
              r1.http_status == 200 and not r1.error and bool((r1.text or "").strip() or r1.has_tool_calls))
    ctx.check("orq.db: so o primeiro foi gravado", "1 linha, prompt > 0", f"{len(rows)} linha(s): " + ", ".join(
        f"prompt={x.get('prompt_tokens')}" for x in rows[:3]), len(rows) == 1 and (rows[0].get("prompt_tokens") or 0) > 0)
    ctx.note("evento dup_dropped: " + (", ".join(f"gap_ms={e.get('gap_ms')} first_msgs={e.get('first_msgs')} msgs={e.get('msgs')}"
                                                 for e in evs) if evs else "NENHUM no events.jsonl"))
    ctx.sleep(1.2)
    r3 = ctx.must(ctx.ask("N+2 (passo seguinte: nao descartar)", S, n_msgs + [A(ctx.answer(r1)), U("Question 3: reply with the single word YES.")]))
    ctx.check("passo seguinte nao e descartado", "sem X-Orq-Dup-Dropped e HTTP 200",
              f"dropped={r3.dup_dropped} HTTP {r3.http_status}", not r3.dup_dropped and r3.http_status == 200)


def _events_mark(ctx: Ctx) -> int:
    import os
    try:
        return os.path.getsize(ctx.env.events_path)
    except OSError:
        return 0


# ------------------------------------------------------------------------------------------------ 14

@scenario(14, "conversa grande: disco/RAM e compactacao (--large)", large=True)
def s14(ctx: Ctx):
    """(--large) Conversa grande (>= 100K tokens) que vai para o park (RAM ou disco) e volta; conversa morta nao grava.

    Testa: L1 (>= 100K tokens a frio: minutos), T1 (outra sessao: L vai para o park, RAM ou disco), L2 (L volta:
      cache e tempo registrados, e se veio do disco), T2 (L de novo no park) e C1 (a mesma sessao de L manda um
      prompt novo = compactacao: a conversa morta de >= 100K, parada no park, e DESCARTADA sem gravar) e C2.
    Por que: a compactacao do opencode deixava ~4 GB de conversa morta indo para o NVMe; e o retorno do disco
      (~6 s a 112K) precisa preservar o cache.
    Esperado (engine corrigido): L2 com cache_read >= 95% do prompt de L1 (tempo de volta registrado; se
      `from the disk`, o caminho do disco foi exercitado); em C1: `dropped a parked conversation` e NENHUMA linha de
      gravacao em disco de uma conversa do tamanho de L; C2 com cache_read >= 95% do prompt de C1.
    Sintoma no engine atual: sem o descarte, a conversa morta vai para o disco (linha `... to the disk ... GiB
      written` com ~100K posicoes).
    Criterio: ver Esperado. A conversa so vai ao disco se a RAM fixada (IK2_PARK_GB/IK2_PARK_FREE_GB) nao der;
      o cenario informa em qual caminho foi (nao forca).
    """
    if not getattr(ctx.args, "large", False):
        raise SkipScenario("so com --large (leitura a frio de >= 100K tokens leva minutos)")
    big_lines = int(getattr(ctx.args, "large_lines", 3000))
    S = Conv(ctx, "L", lines=big_lines)
    l1 = S.step("L1 (frio, >= 100K tokens)")
    if not ctx.dry and l1.prompt < 100_000:
        ctx.note(f"L1 tem {l1.prompt} tokens (< 100K): aumente --large-lines (3000 ~ 105K)")
    Tt = Conv(ctx, "T")
    t1 = Tt.step("T1 (outra sessao: L vai para o park)")
    lg = list(t1.log)
    l2 = S.step("L2 (L volta do park)")
    ctx.check_cache("L2 volta com o cache de L1", l2, l1.prompt, F_CONT, "prompt de L1")
    from_disk = [e for e in kinds(park_events(l2.log), "in") if len(e.nums) > 2 and e.nums[2]]
    to_disk = kinds(park_events(lg + l2.log), "out_disk", "to_disk")
    ctx.note(f"caminho: {'DISCO' if from_disk else 'RAM'} (gravacoes em disco no periodo: {len(to_disk)}); "
             f"volta de L: total={l2.total_s:.1f}s ttft={l2.ttft_s}")
    t2 = Tt.step("T2 (L de novo no park)")
    d1 = U(ctx.big(max(ctx.lines, 100)) + "\nQuestion 1: reply with the single word OK.")
    c1 = ctx.must(ctx.ask("C1 (compactacao: prompt novo da sessao de L)", S.sess, [d1]))
    dd = kinds(park_events(c1.log), "dropped_parked", "dropped_model")
    ctx.check("C1: conversa morta descartada", "`dropped a parked conversation` (ou `dropped the conversation in the model`)",
              f"{len(dd)}: " + ("; ".join(e.raw[-80:] for e in dd[:2]) if dd else "nenhuma"), bool(dd))
    big_writes = [e for e in kinds(park_events(c1.log), "out_disk", "to_disk") if e.n >= 0.9 * l1.prompt]
    ctx.check("C1: nenhuma gravacao da conversa morta", f"0 gravacoes de ~{l1.prompt} posicoes", f"{len(big_writes)}", not big_writes)
    c2 = ctx.must(ctx.ask("C2 (estende C1)", S.sess, [d1, A(ctx.answer(c1)), U("Question 2: reply with the single word YES.")]))
    ctx.check_cache("C2 com cache", c2, c1.prompt, F_CONT, "prompt de C1")
    _ = t2
