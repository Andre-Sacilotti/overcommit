// subagent-serial (opencode 2.4+): o agente principal delega tudo e segue trabalhando; os subagentes em modelo local
// nascem todos na hora, mas so um por sessao principal fala com o modelo de cada vez.
//
// Como era (ate 12/12/2026): a fila segurava a CHAMADA da tool `subagent` (hook execute.before). O primeiro filho ia para
// segundo plano, mas a chamada do segundo so voltava quando o primeiro terminava, e o pai ficava parado nela.
//
// Como e: a tool nunca espera. Quem espera e o pedido do FILHO ao modelo (hook `model.request` da sessao, que o runtime
// aguarda antes de abrir o HTTP). O filho que esta na fila existe, aparece na lista e nao gastou nada: nem prompt lido,
// nem vaga no motor. Quando o da vez termina (fim da execucao dele), o proximo passa, em ordem de chegada.
//
//   - Fila por sessao principal (SUBAGENT_SERIAL_SCOPE=session, o padrao): duas sessoes principais tem cada uma o seu
//     subagente rodando. `global`: um so no processo todo.
//   - SUBAGENT_SERIAL_MAX (padrao 1): quantos rodam ao mesmo tempo em cada fila.
//   - So entra na fila pedido de subagente a um provedor de SUBAGENT_SERIAL_PROVIDERS (padrao: local). Modelo remoto passa.
//   - Um subagente lancado por outro subagente roda na vez de quem o lancou (senao um esperaria o outro para sempre). A vez
//     so acaba quando a familia toda parou.
//   - Mensagem nova para um filho que ja tinha terminado: entra na fila de novo.
//
// Fim do subagente que deu certo: avisa o orquestrador (POST /sessions/end), ANTES de passar a vez. O motor marca a
// conversa como descartavel: nao copia para a RAM nem grava no SSD quando precisar do lugar. Enquanto ninguem precisa,
// ela fica onde esta, e uma mensagem nova para o mesmo filho ainda a aproveita. Filho interrompido ou com erro nao e
// avisado: pode ser retomado. Sem orquestrador no ar, o aviso se perde e a conversa segue as regras comuns.
//
// Salvaguardas: erro no plugin = o pedido segue sem fila. Sair da fila: (a) chegou a vez; (b) a execucao do filho acabou
// enquanto esperava (interrompido); (c) a vez de quem esta na frente passou de SUBAGENT_SERIAL_MAX_HOLD_MS (3 h).
// Se o evento de fim de quem tem a vez se perder (ex.: o plugin recarregou bem na hora), session.wait mostra que a sessao
// parou e a fila anda do mesmo jeito, sem avisar o orquestrador.
// Desligar: SUBAGENT_SERIAL=0. Log: ~/.local/state/orquestrator/subagent-serial.log

import fs from "node:fs"
import os from "node:os"
import path from "node:path"

const env = process.env
const ENABLED = env.SUBAGENT_SERIAL !== "0"
const PROVIDERS = new Set(
  (env.SUBAGENT_SERIAL_PROVIDERS || "local")
    .split(",")
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean),
)
const MAX = Math.max(1, Math.floor(Number(env.SUBAGENT_SERIAL_MAX)) || 1)
const GLOBAL = (env.SUBAGENT_SERIAL_SCOPE || "session").toLowerCase() === "global"
const LOOKUP_TIMEOUT_MS = Number(env.SUBAGENT_SERIAL_LOOKUP_TIMEOUT_MS || 3000)
const MAX_HOLD_MS = Number(env.SUBAGENT_SERIAL_MAX_HOLD_MS || 3 * 3600_000)
const IDLE_GRACE_MS = Number(env.SUBAGENT_SERIAL_IDLE_GRACE_MS || 5000)
const ORQ_URL = env.SUBAGENT_SERIAL_ORQ_URL ?? "http://127.0.0.1:8080"
const ORQ_TIMEOUT_MS = Number(env.SUBAGENT_SERIAL_ORQ_TIMEOUT_MS || 1500)
const LOG = env.SUBAGENT_SERIAL_LOG || path.join(os.homedir(), ".local/state/orquestrator/subagent-serial.log")
const STARTED = "session.execution.started"
const ENDED = ["session.execution.succeeded", "session.execution.failed", "session.execution.interrupted"]

function log(line) {
  try {
    fs.mkdirSync(path.dirname(LOG), { recursive: true })
    fs.appendFileSync(LOG, `${new Date().toISOString()} [pid ${process.pid}] ${line}\n`)
  } catch {}
}

const secs = (ms) => `${Math.round(ms / 1000)}s`
const sleep = (ms) =>
  new Promise((r) => {
    setTimeout(r, ms).unref?.()
  })

async function timed(fn, ms, what) {
  let timer
  try {
    return await Promise.race([
      fn(),
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(`passou de ${ms}ms`)), ms)
      }),
    ])
  } catch (err) {
    log(`erro ${what}: ${err?.message || err}`)
    return null
  } finally {
    clearTimeout(timer)
  }
}

// untilIdle(sid): promessa que vira true quando a sessao nao esta (mais) rodando, ou null se nao da para saber.
export function createQueue({
  max = MAX,
  global = GLOBAL,
  maxHoldMs = MAX_HOLD_MS,
  idleGraceMs = IDLE_GRACE_MS,
  onFinished = async () => {},
  untilIdle = async () => null,
} = {}) {
  const lanes = new Map() // fila -> { turns: Map<filho, vez>, waiting: [espera] }

  // So tira do mapa a propria fila: depois de uma espera (o aviso do fim) ja pode haver outra com a mesma chave.
  const forgetIfEmpty = (lane) => {
    if (!lane.turns.size && !lane.waiting.length && lanes.get(lane.key) === lane) lanes.delete(lane.key)
  }

  function join(lane, turn, sid) {
    turn.members.add(sid)
    turn.all.add(sid)
    if (turn.guarded.has(sid)) return
    turn.guarded.add(sid)
    guard(lane, turn, sid)
      .catch((err) => log(`vigia de ${sid}: ${err?.message || err}`))
      .finally(() => turn.guarded.delete(sid))
  }

  // O evento de fim e quem normalmente encerra a vez; isto cobre o evento que nao chegou.
  async function guard(lane, turn, sid) {
    const holds = () => lane.turns.get(turn.top) === turn && turn.members.has(sid)
    for (;;) {
      if (!(await untilIdle(sid))) return
      await sleep(idleGraceMs)
      if (!holds()) return
      const still = await Promise.race([untilIdle(sid), sleep(1000).then(() => "rodando")])
      if (still === null || !holds()) return
      if (still === "rodando") continue // voltou a trabalhar
      log(`${sid} parou sem evento de fim: a fila anda`)
      return ended(sid, false)
    }
  }

  const laneOf = (root) => {
    const key = global ? "*" : root
    let lane = lanes.get(key)
    if (!lane) lanes.set(key, (lane = { key, turns: new Map(), waiting: [] }))
    return lane
  }

  function grant(lane, top, first) {
    const turn = { top, since: Date.now(), members: new Set(), all: new Set(), guarded: new Set(), failed: false, ending: false }
    turn.timer = setTimeout(() => {
      log(`a vez de ${top} passou de ${secs(maxHoldMs)}: a fila anda`)
      drop(lane, turn)
    }, maxHoldMs)
    turn.timer.unref?.()
    lane.turns.set(top, turn)
    join(lane, turn, first)
    return turn
  }

  function next(lane) {
    while (lane.turns.size < max && lane.waiting.length) {
      const w = lane.waiting.shift()
      const turn = grant(lane, w.top, w.sids.values().next().value)
      for (const sid of w.sids) join(lane, turn, sid)
      log(`passou ${w.top} (esperou ${secs(Date.now() - w.since)}, faltam ${lane.waiting.length})`)
      w.resolve()
    }
    forgetIfEmpty(lane)
  }

  function drop(lane, turn) {
    clearTimeout(turn.timer)
    if (lane.turns.get(turn.top) === turn) lane.turns.delete(turn.top)
    next(lane)
  }

  async function ended(sid, ok) {
    for (const lane of [...lanes.values()]) {
      for (const w of [...lane.waiting]) {
        if (!w.sids.delete(sid) || w.sids.size) continue
        lane.waiting = lane.waiting.filter((x) => x !== w)
        log(`saiu da fila ${w.top}: a execucao acabou antes da vez`)
        w.resolve()
      }
      for (const turn of [...lane.turns.values()]) {
        if (!turn.members.delete(sid)) continue
        if (!ok) turn.failed = true
        if (turn.members.size) continue
        log(`terminou ${turn.top} (${ok ? "ok" : "interrompido ou com erro"}) depois de ${secs(Date.now() - turn.since)}`)
        turn.ending = true
        if (!turn.failed) await onFinished([...turn.all]) // antes de passar a vez: o proximo e quem tomaria o lugar no motor
        if (turn.ending) drop(lane, turn)
      }
      forgetIfEmpty(lane)
    }
  }

  return {
    lanes,
    // A espera de `sid` (filho de `top`, da sessao principal `root`) pela vez. Volta na hora quando ela ja e dele.
    async acquire({ root, top, sid }) {
      const lane = laneOf(root)
      const turn = lane.turns.get(top)
      if (turn) {
        join(lane, turn, sid)
        turn.ending = false // voltou a trabalhar enquanto o aviso do fim saia: a vez continua dele
        return
      }
      const same = lane.waiting.find((w) => w.top === top)
      if (same) {
        same.sids.add(sid)
        return same.promise
      }
      if (lane.turns.size < max && !lane.waiting.length) {
        grant(lane, top, sid)
        log(`passou ${top} direto`)
        return
      }
      const w = { top, sids: new Set([sid]), since: Date.now() }
      w.promise = new Promise((r) => (w.resolve = r))
      lane.waiting.push(w)
      log(`fila ${top}: atras de ${lane.turns.size + lane.waiting.length - 1}`)
      return w.promise
    },
    started(sid, top) {
      for (const lane of lanes.values()) {
        const turn = lane.turns.get(top)
        if (!turn) continue
        join(lane, turn, sid)
        turn.ending = false
      }
    },
    ended,
  }
}

async function tellOrchestrator(sids) {
  if (!ORQ_URL) return
  await Promise.all(
    sids.map((sid) =>
      timed(
        async () => {
          const r = await fetch(`${ORQ_URL}/sessions/end`, {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({ session: sid }),
          })
          if (!r.ok) throw new Error(`HTTP ${r.status}`)
          log(`avisou o fim de ${sid}: ${JSON.stringify(await r.json())}`)
        },
        ORQ_TIMEOUT_MS,
        `aviso do fim de ${sid}`,
      ),
    ),
  )
}

// Uma instancia do plugin por pasta aberta, todas no mesmo processo: a fila e uma so.
const shared = (globalThis[Symbol.for("subagent-serial/2")] ??= {
  queue: createQueue({ onFinished: tellOrchestrator, untilIdle }),
  family: new Map(), // sessao -> { root, top } (top null: e uma sessao principal)
  waitIdle: null, // session.wait da instancia carregada por ultimo
})

async function untilIdle(sid) {
  if (!shared.waitIdle) return null
  try {
    await shared.waitIdle(sid)
    return true
  } catch {
    return null // sem como saber: vale o limite de tempo da vez
  }
}

async function familyOf(ctx, sid) {
  const known = shared.family.get(sid)
  if (known) return known
  let top = null
  let at = sid
  for (let depth = 0; depth < 16; depth++) {
    const got = await timed(() => ctx.session.get({ sessionID: at }), LOOKUP_TIMEOUT_MS, `session.get(${at})`)
    const info = got?.data ?? got
    if (!info?.id) return null // nao da para saber: sem fila
    if (!info.parentID) break
    top = at
    at = info.parentID
  }
  const family = { root: at, top }
  if (shared.family.size > 4000) for (const k of [...shared.family.keys()].slice(0, 2000)) shared.family.delete(k)
  shared.family.set(sid, family)
  return family
}

async function setup(ctx) {
  if (!ENABLED) return log("desligado (SUBAGENT_SERIAL=0)")

  if (typeof ctx.session.wait === "function") shared.waitIdle = (sid) => ctx.session.wait({ sessionID: sid })

  await ctx.session.hook("model.request", async (ev) => {
    try {
      if (ev?.kind === "generate") return // pedido avulso, fora de uma execucao: nao teria evento de fim
      const local = PROVIDERS.has(String(ev?.model?.providerID || "").toLowerCase())
      const family = await familyOf(ctx, ev.sessionID)
      if (!family?.top) return
      if (local) await shared.queue.acquire({ ...family, sid: ev.sessionID })
      // neto em modelo remoto: nao espera, mas enquanto roda a vez continua com quem o lancou
      else if (family.top !== ev.sessionID) shared.queue.started(ev.sessionID, family.top)
    } catch (err) {
      log(`erro em model.request: ${err?.stack || err}`) // o pedido segue
    }
  })

  ;(async () => {
    for await (const ev of ctx.event.subscribe({ types: [STARTED, ...ENDED] })) {
      try {
        const sid = (ev?.data ?? ev)?.sessionID
        if (!sid) continue
        if (ev.type === STARTED) {
          const top = shared.family.get(sid)?.top
          if (top) shared.queue.started(sid, top)
        } else {
          // sem esperar: o aviso ao orquestrador nao segura os eventos seguintes
          shared.queue.ended(sid, ev.type === ENDED[0]).catch((err) => log(`fim de ${sid}: ${err?.stack || err}`))
        }
      } catch (err) {
        log(`evento ${ev?.type}: ${err}`)
      }
    }
  })().catch((err) => log(`assinatura de eventos terminou: ${err}`))

  log(`carregado: provedores=${[...PROVIDERS].join(",")} fila=${GLOBAL ? "global" : "por sessao principal"} max=${MAX} orquestrador=${ORQ_URL || "-"}`)
}

export default { id: "subagent-serial", setup }
