// persistent-reasoning (opencode 2.4+): modo de raciocinio persistente por sessao, no espirito do
// "persistent reasoning" da OpenAI, adaptado ao loop agentico do opencode e a modelos locais.
//
// A sessao so entra no modo quando o usuario invoca o comando `/persistent` (ou quando o modo ja esta
// ligado nela). Sessao nenhuma e tocada antes disso: os hooks retornam sem mexer em system, mensagens ou
// ferramentas, e as ferramentas proprias sao escondidas do request (ficam registradas globalmente por
// causa da API de tools do opencode, mas saem de `event.tools` em toda sessao sem run).
//
// O que o modo faz:
//   - `/persistent [duracao] <objetivo>` liga o modo: prazo absoluto em UTC (padrao 24h; ex.: 30m, 2h).
//   - A cada passo do modelo, o hook `context` poe um bloco estatico no system (objetivo, prazo, regras;
//     muda so em ativacao/renovacao, para preservar o cache de prefixo) e um lembrete na CAUDA das
//     mensagens (hora UTC, restante, estado, diario de notas; muda a cada passo, so na cauda).
//   - Ferramentas so visiveis no modo: `persistent_clock` (hora/prazo/restante), `persistent_note`
//     (diario append-only que sobrevive a compactacao) e `persistent_done` (marca o objetivo cumprido).
//   - Quando o turno termina sem `persistent_done`, o hook `experimental.idle` admite uma mensagem
//     sintetica de continuacao NA MESMA execucao; isso nao dispara o hook `prompt` e nao renova o prazo.
//   - O run so acaba quando o objetivo e marcado como cumprido (`done`) ou quando o prazo vence
//     (`incomplete` / `reasoning_deadline_exceeded`). Nao ha contador de falhas nem pausa por erro:
//     execucao que falha agenda nova tentativa depois de PERSISTENT_RETRY_MS (padrao 15s) ate o prazo.
//     Interrupcao manual (Esc) suspende a continuacao ate nova mensagem do usuario ou `/persistent extend`.
//   - Novo turno do usuario depois de `done`/`incomplete` (com o modo ainda ligado) abre uma janela nova
//     (`turn_start`). Mensagem no meio do run e steer: nao renova. `/persistent extend [duracao]` renova
//     (`updated`). `/persistent off` desliga e tira o run.
//   - Compactacao nao renova o prazo; o estado vive fora do transcript e o bloco/lembrete voltam a ser
//     injetados depois dela. O diario vai junto.
//
// Espelho: cada transicao faz um upsert best-effort em POST {orquestrador}/api/persistent/upsert com
// hash curto da sessao (nunca o id), objetivo, notas e resultados intermediarios (se PERSISTENT_SHARE_CONTENT
// != "0"). O dashboard le isso de orq.db. Se o orquestrador estiver fora, o run segue normalmente.
//
// Estado local: ~/.local/state/orquestrador/persistent-reasoning/state.json (0600; o id da sessao fica so
// aqui e no log local, nunca no orquestrador). Log: ~/.local/state/orquestrador/persistent-reasoning.log.
// Desligar: PERSISTENT=0.

import fs from "node:fs"
import os from "node:os"
import path from "node:path"
import crypto from "node:crypto"

const TOOL_NAMES = ["persistent_clock", "persistent_done", "persistent_note"]
const TOOL_DEFS = {
  persistent_clock: {
    description:
      "Return the current UTC time together with the persistent reasoning deadline and remaining time for this session.",
    input: { type: "object", properties: {}, additionalProperties: false },
  },
  persistent_note: {
    description:
      "Append a short note to the persistent reasoning journal of this run: what you tried, what happened, what to try next. The journal is injected into every following step and survives context compaction; use it to remember lessons and avoid repeating failed approaches.",
    input: {
      type: "object",
      properties: {
        text: { type: "string", description: "Concise note to remember across attempts and compaction." },
      },
      required: ["text"],
      additionalProperties: false,
    },
  },
  persistent_done: {
    description:
      "Declare the persistent objective verified as achieved. Call only after checking the objective against real evidence. The run stops auto-continuing after this call; then write the final answer to the user.",
    input: {
      type: "object",
      properties: {
        summary: { type: "string", description: "Concise description of what was achieved." },
        evidence: { type: "string", description: "Concrete verification: checks, commands, outputs, files." },
      },
      required: ["summary"],
      additionalProperties: false,
    },
  },
}

const STATES = new Set(["active", "done", "incomplete"])
const COMMAND_HELP = "Modo persistente: /persistent [duracao] <objetivo> (padrao 24h; ex.: 30m, 2h, 24h); /persistent extend [duracao]; /persistent off"

function clip(value, limit) {
  const s = String(value ?? "")
  if (s.length <= limit) return s
  return s.slice(0, limit - 1) + "…"
}

function unwrap(value) {
  return value && typeof value === "object" && "data" in value ? value.data : value
}

export function parseDuration(text) {
  if (typeof text !== "string") return null
  const m = text.trim().match(/^(\d+(?:\.\d+)?)([smhd])$/i)
  if (!m) return null
  const mult = { s: 1, m: 60, h: 3600, d: 86400 }[m[2].toLowerCase()]
  const sec = Math.round(Number(m[1]) * mult)
  return Number.isFinite(sec) && sec > 0 ? sec : null
}

export function formatWindow(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0))
  if (s % 86400 === 0 && s >= 86400) return `${s / 86400}d`
  if (s % 3600 === 0 && s >= 3600) return `${s / 3600}h`
  if (s % 60 === 0 && s >= 60) return `${s / 60}m`
  return `${s}s`
}

export function formatRemaining(ms) {
  const total = Math.max(0, Math.ceil(Number(ms) / 1000))
  const d = Math.floor(total / 86400)
  const h = Math.floor((total % 86400) / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  if (d > 0) return `${d}d ${h}h ${String(m).padStart(2, "0")}m`
  if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`
  if (m > 0) return `${m}m ${String(s).padStart(2, "0")}s`
  return `${s}s`
}

export function parsePersistentCommand(text) {
  const raw = String(text ?? "").trim()
  if (!raw) return { action: "help", durationS: null, objective: "" }
  const tokens = raw.split(/\s+/)
  const head = tokens[0].toLowerCase()
  if (head === "off") return { action: "off", durationS: null, objective: "" }
  if (head === "extend") {
    const maybe = tokens[1]
    const dur = maybe ? parseDuration(maybe) : null
    return { action: "extend", durationS: dur, objective: tokens.slice(dur ? 2 : 1).join(" ").trim() }
  }
  let durationS = null
  let rest = tokens
  const firstDur = parseDuration(tokens[0])
  if (firstDur) {
    durationS = firstDur
    rest = tokens.slice(1)
  }
  const objective = rest.join(" ").trim()
  if (!objective) return { action: "help", durationS, objective: "" }
  return { action: "start", durationS, objective }
}

export function settingsFromEnv(env = process.env) {
  const stateDir = env.PERSISTENT_STATE_DIR || path.join(os.homedir(), ".local/state/orquestrador/persistent-reasoning")
  let orqUrl = env.PERSISTENT_ORQ_URL === undefined ? "http://127.0.0.1:8080" : String(env.PERSISTENT_ORQ_URL)
  orqUrl = orqUrl.trim().replace(/\/+$/, "")
  const num = (value, fallback, min = 0) => {
    const n = Number(value)
    return Number.isFinite(n) && n >= min ? n : fallback
  }
  return {
    enabled: env.PERSISTENT !== "0",
    stateDir,
    stateFile: path.join(stateDir, "state.json"),
    logFile: env.PERSISTENT_LOG || path.join(os.homedir(), ".local/state/orquestrador/persistent-reasoning.log"),
    orqUrl: orqUrl === "0" ? "" : orqUrl,
    shareContent: env.PERSISTENT_SHARE_CONTENT !== "0",
    defaultDurationS: parseDuration(env.PERSISTENT_DEFAULT_DURATION || "24h") || 86400,
    retryMs: num(env.PERSISTENT_RETRY_MS, 15000, 0),
    resumeDelayMs: num(env.PERSISTENT_RESUME_MS, 3000, 0),
    mirrorTimeoutMs: num(env.PERSISTENT_ORQ_TIMEOUT_MS, 1500, 50),
    saveDebounceMs: num(env.PERSISTENT_SAVE_MS, 250, 0),
    mirrorDebounceMs: num(env.PERSISTENT_MIRROR_MS, 250, 0),
    maxNotesChars: 8000,
    maxNoteChars: 4000,
    maxObjectiveChars: 4000,
    maxResults: 30,
    maxResultChars: 4000,
  }
}

const sidTag = (sid) => crypto.createHash("sha256").update(String(sid)).digest("hex").slice(0, 8)

function log(cfg, line) {
  try {
    fs.mkdirSync(path.dirname(cfg.logFile), { recursive: true })
    fs.appendFileSync(cfg.logFile, `${new Date().toISOString()} [pid ${process.pid}] ${line}\n`)
  } catch {}
}

function sharedFor(stateDir) {
  const key = Symbol.for(`persistent-reasoning/v1:${stateDir}`)
  if (!globalThis[key]) {
    globalThis[key] = {
      runs: new Map(),
      timers: new Map(),
      loaded: false,
      ctx: null,
      dirty: new Map(),
      flushTimer: null,
      flushing: false,
      saveTimer: null,
      saveDirty: false,
      seenEvents: new Set(),
      seenOrder: [],
      resumeScheduled: false,
      mirrorErrAt: 0,
      idleBusy: new Set(),
    }
  }
  return globalThis[key]
}

// Usado so pelos testes: apaga o estado compartilhado daquele diretorio.
export function resetShared(stateDir) {
  const key = Symbol.for(`persistent-reasoning/v1:${stateDir}`)
  const sh = globalThis[key]
  if (sh) {
    for (const t of sh.timers.values()) clearTimeout(t)
    if (sh.flushTimer) clearTimeout(sh.flushTimer)
    if (sh.saveTimer) clearTimeout(sh.saveTimer)
  }
  delete globalThis[key]
}

// ------------------------------------------------------------------ estado em disco
function normalizeRun(raw, cfg, sid) {
  if (!raw || typeof raw !== "object" || !raw.run_id) return null
  if (!STATES.has(raw.state)) return null
  const now = Date.now()
  const number = (v, fallback) => (Number.isFinite(Number(v)) ? Number(v) : fallback)
  const run = {
    session_id: sid,
    run_id: String(raw.run_id),
    state: raw.state,
    reason: typeof raw.reason === "string" ? raw.reason.slice(0, 64) : "activated",
    objective: clip(String(raw.objective ?? ""), cfg.maxObjectiveChars),
    duration_s: number(raw.duration_s, cfg.defaultDurationS) > 0 ? number(raw.duration_s, cfg.defaultDurationS) : cfg.defaultDurationS,
    started_at: number(raw.started_at, now),
    updated_at: number(raw.updated_at, now),
    deadline: number(raw.deadline, now + cfg.defaultDurationS * 1000),
    ended_at: raw.ended_at == null ? null : number(raw.ended_at, now),
    steps: Math.max(0, Math.floor(number(raw.steps, 0))),
    attempts: Math.max(0, Math.floor(number(raw.attempts, 0))),
    wrapup_sent: !!raw.wrapup_sent,
    suspended: !!raw.suspended,
    final_captured: !!raw.final_captured,
    last_continue_step: Number.isFinite(Number(raw.last_continue_step)) ? Number(raw.last_continue_step) : -1,
    notes: Array.isArray(raw.notes)
      ? raw.notes
          .filter((n) => n && typeof n.text === "string")
          .map((n) => ({ at: number(n.at, now), text: clip(n.text, cfg.maxNoteChars) }))
      : [],
    results: Array.isArray(raw.results)
      ? raw.results
          .filter((r) => r && typeof r === "object")
          .map((r) => {
            const entry = {
              at: number(r.at, now),
              kind: typeof r.kind === "string" ? r.kind.slice(0, 24) : "attempt",
              text: clip(String(r.text ?? ""), cfg.maxResultChars),
            }
            if (r.evidence) entry.evidence = clip(String(r.evidence), 3000)
            if (Array.isArray(r.tools) && r.tools.length) {
              entry.tools = r.tools.filter(Boolean).map((t) => String(t).slice(0, 60)).slice(0, 12)
            }
            return entry
          })
      : [],
    last_error: raw.last_error ? clip(String(raw.last_error), 2000) : null,
    provider: raw.provider ? String(raw.provider).slice(0, 200) : null,
    model: raw.model ? String(raw.model).slice(0, 200) : null,
    agent: raw.agent ? String(raw.agent).slice(0, 200) : null,
  }
  pruneNotes(run, cfg)
  if (run.results.length > cfg.maxResults) run.results = run.results.slice(-cfg.maxResults)
  return run
}

function loadState(cfg, sh) {
  if (sh.loaded) return
  sh.loaded = true
  let obj = null
  try {
    obj = JSON.parse(fs.readFileSync(cfg.stateFile, "utf8"))
  } catch (e) {
    if (e?.code !== "ENOENT") log(cfg, `estado ilegivel em ${cfg.stateFile}: ${e?.message || e}`)
  }
  const rawRuns = obj && obj.runs && typeof obj.runs === "object" ? obj.runs : {}
  for (const [sid, raw] of Object.entries(rawRuns)) {
    const run = normalizeRun(raw, cfg, sid)
    if (run) sh.runs.set(sid, run)
  }
  for (const run of sh.runs.values()) {
    if (run.state === "active" && run.deadline <= Date.now()) expireRun(cfg, sh, run)
    else if (run.state === "active") scheduleDeadline(cfg, sh, run)
    queueMirror(cfg, sh, run)
  }
  if (sh.runs.size) log(cfg, `estado carregado: ${sh.runs.size} run(s)`)
}

function saveNow(cfg, sh) {
  try {
    fs.mkdirSync(cfg.stateDir, { recursive: true, mode: 0o700 })
    const runs = {}
    for (const [sid, run] of sh.runs) runs[sid] = run
    const tmp = `${cfg.stateFile}.${process.pid}.tmp`
    fs.writeFileSync(tmp, JSON.stringify({ version: 1, runs }), { mode: 0o600 })
    fs.renameSync(tmp, cfg.stateFile)
  } catch (e) {
    log(cfg, `erro ao salvar estado: ${e?.message || e}`)
  }
}

function scheduleSave(cfg, sh) {
  sh.saveDirty = true
  if (sh.saveTimer) return
  const fire = () => {
    sh.saveTimer = null
    if (!sh.saveDirty) return
    sh.saveDirty = false
    saveNow(cfg, sh)
  }
  if (cfg.saveDebounceMs <= 0) return fire()
  sh.saveTimer = setTimeout(fire, cfg.saveDebounceMs)
  sh.saveTimer.unref?.()
}

// ------------------------------------------------------------------ espelho no orquestrador
const sec = (ms) => (ms == null ? null : Math.round(Number(ms)) / 1000)

export function mirrorPayload(cfg, run, override = null) {
  const src = override ? { ...run, ...override } : run
  const results = cfg.shareContent
    ? (src.results || []).map((r) => {
        const out = { at: sec(r.at), kind: r.kind || "attempt", text: r.text || "" }
        if (r.evidence) out.evidence = r.evidence
        if (Array.isArray(r.tools) && r.tools.length) out.tools = r.tools.slice(0, 12)
        return out
      })
    : []
  return {
    run_id: src.run_id,
    session_hash: sidTag(src.session_id),
    provider: src.provider || null,
    model: src.model || null,
    agent: src.agent || null,
    objective: cfg.shareContent ? src.objective || "" : "",
    state: src.state,
    reason: src.reason || null,
    duration_s: src.duration_s ?? null,
    started_ts: sec(src.started_at),
    deadline_ts: sec(src.deadline),
    ended_ts: sec(src.ended_at),
    updated_ts: sec(src.updated_at || Date.now()),
    steps: src.steps || 0,
    attempts: src.attempts || 0,
    wrapup: !!src.wrapup_sent,
    notes: cfg.shareContent ? (src.notes || []).map((n) => ({ at: sec(n.at), text: n.text })) : [],
    results,
    last_error: src.last_error || null,
  }
}

function queueMirrorPayload(cfg, sh, payload) {
  if (!cfg.orqUrl || !payload) return
  sh.dirty.set(payload.run_id, payload)
  if (sh.flushTimer) return
  const fire = () => {
    sh.flushTimer = null
    void flushMirror(cfg, sh)
  }
  if (cfg.mirrorDebounceMs <= 0) return fire()
  sh.flushTimer = setTimeout(fire, cfg.mirrorDebounceMs)
  sh.flushTimer.unref?.()
}

function queueMirror(cfg, sh, run, override = null) {
  queueMirrorPayload(cfg, sh, mirrorPayload(cfg, run, override))
}

async function flushMirror(cfg, sh) {
  if (sh.flushing) return
  sh.flushing = true
  try {
    while (sh.dirty.size) {
      const [id, payload] = sh.dirty.entries().next().value
      sh.dirty.delete(id)
      await postMirror(cfg, sh, payload)
    }
  } finally {
    sh.flushing = false
    if (sh.dirty.size && !sh.flushTimer) {
      const fire = () => {
        sh.flushTimer = null
        void flushMirror(cfg, sh)
      }
      if (cfg.mirrorDebounceMs <= 0) fire()
      else {
        sh.flushTimer = setTimeout(fire, cfg.mirrorDebounceMs)
        sh.flushTimer.unref?.()
      }
    }
  }
}

async function postMirror(cfg, sh, payload) {
  if (!cfg.orqUrl || typeof fetch !== "function") return
  const ctl = new AbortController()
  const timer = setTimeout(() => ctl.abort(), cfg.mirrorTimeoutMs)
  timer.unref?.()
  try {
    const r = await fetch(`${cfg.orqUrl}/api/persistent/upsert`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
      signal: ctl.signal,
    })
    if (!r.ok) throw new Error(`HTTP ${r.status}`)
  } catch (e) {
    const now = Date.now()
    if (now - (sh.mirrorErrAt || 0) > 60000) {
      sh.mirrorErrAt = now
      log(cfg, `espelho falhou (${cfg.orqUrl}): ${e?.name === "AbortError" ? "timeout" : e?.message || e}`)
    }
  } finally {
    clearTimeout(timer)
  }
}

function touch(cfg, sh, run, extra = {}) {
  run.updated_at = Date.now()
  scheduleSave(cfg, sh)
  queueMirror(cfg, sh, run, extra)
}

// ------------------------------------------------------------------ timers
function setT(cfg, sh, key, ms, fn) {
  const old = sh.timers.get(key)
  if (old) clearTimeout(old)
  const t = setTimeout(
    () => {
      sh.timers.delete(key)
      try {
        fn()
      } catch (e) {
        log(cfg, `timer ${key}: ${e?.message || e}`)
      }
    },
    Math.max(0, Math.min(Number(ms) || 0, 2147483647)),
  )
  t.unref?.()
  sh.timers.set(key, t)
  return t
}

function clearT(sh, key) {
  const t = sh.timers.get(key)
  if (t) {
    clearTimeout(t)
    sh.timers.delete(key)
  }
}

function clearRunTimers(sh, runId) {
  for (const key of [...sh.timers.keys()]) {
    if (key.endsWith(`:${runId}`)) clearT(sh, key)
  }
}

function scheduleDeadline(cfg, sh, run) {
  clearT(sh, `deadline:${run.run_id}`)
  if (run.state !== "active") return
  const ms = run.deadline - Date.now()
  if (ms <= 0) {
    expireRun(cfg, sh, run)
    return
  }
  setT(cfg, sh, `deadline:${run.run_id}`, ms, () => {
    const cur = sh.runs.get(run.session_id)
    if (!cur || cur.run_id !== run.run_id || cur.state !== "active") return
    if (Date.now() < cur.deadline) scheduleDeadline(cfg, sh, cur)
    else expireRun(cfg, sh, cur)
  })
}

function expireRun(cfg, sh, run) {
  if (!run || run.state !== "active") return
  if (Date.now() < run.deadline) {
    scheduleDeadline(cfg, sh, run)
    return
  }
  run.state = "incomplete"
  run.reason = "reasoning_deadline_exceeded"
  run.ended_at = Date.now()
  run.suspended = false
  run.wrapup_sent = false
  clearT(sh, `deadline:${run.run_id}`)
  clearT(sh, `retry:${run.run_id}`)
  clearT(sh, `resume:${run.run_id}`)
  touch(cfg, sh, run)
  log(cfg, `prazo esgotado em ${sidTag(run.session_id)} (run ${run.run_id})`)
}

// ------------------------------------------------------------------ textos injetados
function notesText(run) {
  const lines = (run.notes || []).map((n) => `- [${new Date(n.at).toISOString().slice(11, 19)}Z] ${n.text}`)
  if (!lines.length) return "(empty)"
  const out = lines.join("\n")
  return out.length > 8000 ? out.slice(out.length - 8000) : out
}

function notesChars(run) {
  return (run.notes || []).reduce((n, x) => n + x.text.length, 0)
}

function buildStaticBlock(run) {
  const deadlineIso = new Date(run.deadline).toISOString()
  return [
    `<context key="persistent-reasoning">`,
    `Persistent reasoning mode is enabled for this session.`,
    `Objective: ${run.objective || "(see the conversation)"}`,
    `Deadline (UTC): ${deadlineIso}`,
    `Time window: ${formatWindow(run.duration_s)}`,
    `Rules:`,
    `- You have until the deadline to achieve the objective. Time spent waiting for tools, model loading, the queue, or approvals counts; the deadline is an absolute UTC cutoff.`,
    `- Work in repeated attempts: question assumptions, verify every constraint with real tools and evidence, and do not repeat approaches that already failed.`,
    `- Each model step receives a <persistent-runtime> reminder (injected by the harness, not a user message) with the current UTC time, remaining time, and your notes journal. Call persistent_clock whenever you need the current time or deadline.`,
    `- Use persistent_note to record lessons, attempts and next steps. The journal is injected into every step and survives context compaction.`,
    `- Call persistent_done(summary, evidence) ONLY when the objective is verified as achieved. Until then, finishing a reply without tool calls does not end the run: the harness automatically continues with a synthetic message, and that continuation does NOT renew the deadline.`,
    `- User messages received while the run is active are steering updates: act on them, but they do not start a new deadline window.`,
    `- When the deadline passes, stop calling tools and write a final report: what was achieved, what is missing, and the evidence.`,
    `</context>`,
  ].join("\n")
}

function buildReminder(run, now) {
  const remaining = run.deadline - now
  const windowMs = Math.max(1, Number(run.duration_s || 0) * 1000)
  const lines = [
    `<persistent-runtime>`,
    `This block is a runtime reminder injected by the harness, not a user message.`,
    `now_utc: ${new Date(now).toISOString()}`,
    `deadline_utc: ${new Date(run.deadline).toISOString()}`,
    `remaining_s: ${Math.max(0, Math.round(remaining / 1000))}`,
    `remaining: ${formatRemaining(remaining)}`,
    `run_state: ${run.state}`,
  ]
  if (run.state === "active") {
    lines.push(`steps: ${run.steps || 0}; auto_continuations: ${run.attempts || 0}`)
    if (remaining <= 0) {
      lines.push(`budget_hint: deadline reached; do not call tools; write your final report now.`)
    } else if (remaining <= Math.min(5 * 60 * 1000, windowMs * 0.05)) {
      lines.push(`budget_hint: less than 5% of the window remains; prioritize verifying and finishing.`)
    } else if (remaining <= windowMs * 0.1) {
      lines.push(`budget_hint: less than 10% of the window remains; start wrapping up after the next verification.`)
    }
  } else if (run.state === "done") {
    lines.push(`objective_status: achieved (persistent_done was called). Write the final answer to the user now; do not start new work.`)
  } else if (run.state === "incomplete") {
    lines.push(`deadline_reached: true. Do not call any tools. Write your final report now: what was achieved, what is missing, and the evidence.`)
  }
  lines.push(`notes_journal:`, notesText(run), `</persistent-runtime>`)
  return lines.join("\n")
}

function buildContinuationText(run, now, why) {
  return [
    `[persistent-reasoning] Automatic continuation (${why}). This is NOT a new user message and does NOT renew the deadline.`,
    `Objective: ${run.objective || "(see the conversation)"}`,
    `Deadline (UTC): ${new Date(run.deadline).toISOString()}; remaining: ${formatRemaining(run.deadline - now)}.`,
    `The objective is not marked done yet. Continue working toward it: check your notes journal, verify evidence, avoid repeating failed approaches. Call persistent_done(summary, evidence) only after the objective is verified as achieved. If the deadline has passed, stop calling tools and write your final report.`,
  ].join("\n")
}

function buildCompactionGuidance(run) {
  return [
    `<context key="persistent-reasoning-compaction">`,
    `This session is in persistent reasoning mode. Preserve in the compaction summary: the objective, the absolute UTC deadline, the run state and the lessons in the notes journal below. Do not invent a new deadline.`,
    `Objective: ${run.objective || "(see the conversation)"}`,
    `Deadline (UTC): ${new Date(run.deadline).toISOString()}`,
    `Run state: ${run.state}`,
    `Notes journal:`,
    notesText(run),
    `</context>`,
  ].join("\n")
}

// ------------------------------------------------------------------ notas e resultados
function pruneNotes(run, cfg) {
  let total = (run.notes || []).reduce((n, x) => n + x.text.length + 8, 0)
  while (run.notes.length > 1 && total > cfg.maxNotesChars) {
    const dropped = run.notes.shift()
    total -= dropped.text.length + 8
  }
  if (run.notes.length === 1 && run.notes[0].text.length > cfg.maxNotesChars) {
    run.notes[0].text = clip(run.notes[0].text, cfg.maxNotesChars)
  }
}

function addNote(cfg, run, text) {
  const clean = clip(String(text ?? "").trim(), cfg.maxNoteChars)
  if (!clean) return false
  run.notes.push({ at: Date.now(), text: clean })
  pruneNotes(run, cfg)
  return true
}

function addResult(cfg, run, { kind = "attempt", text = "", evidence = "", tools = [] } = {}) {
  const clean = clip(String(text ?? "").trim(), cfg.maxResultChars)
  if (!clean && !evidence) return null
  const entry = { at: Date.now(), kind: String(kind).slice(0, 24), text: clean }
  if (evidence) entry.evidence = clip(String(evidence).trim(), 3000)
  if (Array.isArray(tools) && tools.length) {
    entry.tools = tools.filter(Boolean).map((t) => String(t).slice(0, 60)).slice(0, 12)
  }
  run.results.push(entry)
  while (run.results.length > cfg.maxResults) run.results.shift()
  return entry
}

// ------------------------------------------------------------------ ciclo de vida do run
function newRunId() {
  return "pr_" + crypto.randomBytes(6).toString("hex")
}

function startRun(cfg, sh, sid, { objective, durationS, reason = "activated" }) {
  const old = sh.runs.get(sid)
  if (old) {
    clearRunTimers(sh, old.run_id)
    if (old.state === "active") {
      // o run antigo foi substituido por um novo objetivo: fecha a linha dele no espelho
      const endedAt = Date.now()
      queueMirror(cfg, sh, { ...old, state: "stopped", reason: "superseded", ended_at: endedAt, updated_at: endedAt, wrapup_sent: false })
    }
  }
  const now = Date.now()
  const dur = Number(durationS) > 0 ? Number(durationS) : cfg.defaultDurationS
  const run = {
    session_id: sid,
    run_id: newRunId(),
    state: "active",
    reason,
    objective: clip(String(objective ?? "").trim(), cfg.maxObjectiveChars) || "(no objective text)",
    duration_s: dur,
    started_at: now,
    updated_at: now,
    deadline: now + Math.round(dur * 1000),
    ended_at: null,
    steps: 0,
    attempts: 0,
    wrapup_sent: false,
    suspended: false,
    final_captured: false,
    last_continue_step: -1,
    notes: [],
    results: [],
    last_error: null,
    provider: old?.provider ?? null,
    model: old?.model ?? null,
    agent: old?.agent ?? null,
  }
  sh.runs.set(sid, run)
  scheduleDeadline(cfg, sh, run)
  touch(cfg, sh, run)
  log(cfg, `run ${run.run_id} ativado em ${sidTag(sid)} (${reason}, janela ${formatWindow(dur)})`)
  return run
}

function extendRun(cfg, sh, run, durationS) {
  const dur =
    Number(durationS) > 0
      ? Number(durationS)
      : Number(run.duration_s) > 0
        ? Number(run.duration_s)
        : cfg.defaultDurationS
  clearRunTimers(sh, run.run_id)
  const now = Date.now()
  run.duration_s = dur
  run.deadline = now + Math.round(dur * 1000)
  run.state = "active"
  run.reason = "updated"
  run.ended_at = null
  run.wrapup_sent = false
  run.suspended = false
  run.final_captured = false
  run.last_continue_step = -1
  run.last_error = null
  scheduleDeadline(cfg, sh, run)
  touch(cfg, sh, run)
  log(cfg, `run ${run.run_id} renovado em ${sidTag(run.session_id)} (janela ${formatWindow(dur)})`)
}

function stopRun(cfg, sh, sid, reason = "stopped") {
  const run = sh.runs.get(sid)
  if (!run) return null
  clearRunTimers(sh, run.run_id)
  const now = Date.now()
  const ended = { ...run, state: "stopped", reason, ended_at: now, updated_at: now, wrapup_sent: false }
  queueMirror(cfg, sh, ended)
  sh.runs.delete(sid)
  saveNow(cfg, sh)
  log(cfg, `run ${run.run_id} encerrado em ${sidTag(sid)} (${reason})`)
  return ended
}

// ------------------------------------------------------------------ captura de resposta e continuacao
async function captureLastAnswer(ctx, sid) {
  try {
    if (typeof ctx?.session?.context !== "function") return null
    const msgs = unwrap(await ctx.session.context({ sessionID: sid }))
    if (!Array.isArray(msgs)) return null
    for (let i = msgs.length - 1; i >= 0; i--) {
      const m = msgs[i]
      const kind = m?.type || m?.role
      if (kind !== "assistant") continue
      const parts = Array.isArray(m?.content) ? m.content : Array.isArray(m?.parts) ? m.parts : []
      const texts = []
      const tools = []
      for (const p of parts) {
        if (p?.type === "text" && typeof p.text === "string" && p.text.trim()) texts.push(p.text)
        else if (p?.type === "tool" && p.name) tools.push(String(p.name))
      }
      const text = texts.join("\n").trim()
      if (!text && !tools.length) continue
      return { text, tools }
    }
  } catch {}
  return null
}

async function admitContinuation(cfg, sh, ctx, run, why, description) {
  try {
    await ctx.session.synthetic({
      sessionID: run.session_id,
      text: buildContinuationText(run, Date.now(), why),
      description: description || "persistent-reasoning: automatic continuation",
    })
    run.attempts = (run.attempts || 0) + 1
    run.last_error = null
    run.last_continue_step = run.steps || 0
    touch(cfg, sh, run)
    log(cfg, `continuacao (${why}) admitida em ${sidTag(run.session_id)} (tentativa ${run.attempts})`)
    return true
  } catch (e) {
    run.last_error = clip(String(e?.message || e), 1000)
    touch(cfg, sh, run)
    log(cfg, `falha ao admitir continuacao em ${sidTag(run.session_id)}: ${e?.message || e}`)
    return false
  }
}

function scheduleRetry(cfg, sh, run) {
  if (run.state !== "active") return
  const now = Date.now()
  if (now >= run.deadline) {
    expireRun(cfg, sh, run)
    return
  }
  if (sh.timers.has(`retry:${run.run_id}`)) return
  const delay = Math.max(0, Math.min(cfg.retryMs, run.deadline - now))
  setT(cfg, sh, `retry:${run.run_id}`, delay, () => void retryRun(cfg, sh, run.run_id))
}

async function sessionInfo(ctx, sid) {
  try {
    if (typeof ctx?.session?.get !== "function") return null
    return unwrap(await ctx.session.get({ sessionID: sid }))
  } catch {
    return null
  }
}

async function retryRun(cfg, sh, runId) {
  const run = [...sh.runs.values()].find((r) => r.run_id === runId)
  if (!run || run.state !== "active" || run.suspended) return
  if (Date.now() >= run.deadline) {
    expireRun(cfg, sh, run)
    return
  }
  const ctx = sh.ctx
  if (!ctx) return
  const info = await sessionInfo(ctx, run.session_id)
  if (info && info.time && info.time.busy) return // ainda executando; o idle hook continua
  const ok = await admitContinuation(cfg, sh, ctx, run, "retry after execution failure", "persistent-reasoning: retry after failure")
  if (!ok) scheduleRetry(cfg, sh, run)
}

async function resumeRun(cfg, sh, runId) {
  const run = [...sh.runs.values()].find((r) => r.run_id === runId)
  if (!run || run.state !== "active" || run.suspended) return
  if (Date.now() >= run.deadline) {
    expireRun(cfg, sh, run)
    return
  }
  const ctx = sh.ctx
  if (!ctx) return
  const info = await sessionInfo(ctx, run.session_id)
  if (!info || (info.time && info.time.busy)) return
  await admitContinuation(cfg, sh, ctx, run, "resuming active run after restart", "persistent-reasoning: resume after restart")
}

function scheduleResume(cfg, sh) {
  if (sh.resumeScheduled) return
  sh.resumeScheduled = true
  for (const run of sh.runs.values()) {
    if (run.state !== "active" || run.suspended) continue
    if (run.deadline <= Date.now()) continue
    setT(cfg, sh, `resume:${run.run_id}`, cfg.resumeDelayMs, () => void resumeRun(cfg, sh, run.run_id))
  }
}

function extractError(data) {
  const e = data?.error
  if (!e) return data?.message ? String(data.message) : "execution failed"
  if (typeof e === "string") return e
  const msg = e.message || e.type || JSON.stringify(e)
  return String(msg || "execution failed")
}

function handleEvent(ev, cfg, sh) {
  if (!ev || !ev.type) return
  if (ev.id) {
    if (sh.seenEvents.has(ev.id)) return
    sh.seenEvents.add(ev.id)
    sh.seenOrder.push(ev.id)
    if (sh.seenOrder.length > 1000) sh.seenEvents.delete(sh.seenOrder.shift())
  }
  const data = ev.data ?? ev
  const sid = data?.sessionID
  const run = sid ? sh.runs.get(sid) : null
  if (!run) return // sessao que nao invocou o modo: ignora
  if (ev.type === "session.execution.failed") {
    if (run.state !== "active") return
    run.last_error = clip(extractError(data), 1000)
    touch(cfg, sh, run)
    scheduleRetry(cfg, sh, run)
    log(cfg, `execucao falhou em ${sidTag(sid)}: nova tentativa em ${Math.round(cfg.retryMs / 1000)}s (run ${run.run_id})`)
  } else if (ev.type === "session.execution.interrupted") {
    if (run.state !== "active") return
    clearT(sh, `retry:${run.run_id}`)
    clearT(sh, `resume:${run.run_id}`)
    run.suspended = true
    touch(cfg, sh, run)
    log(cfg, `execucao interrompida em ${sidTag(sid)}: continuacao suspensa ate nova mensagem ou extend`)
  }
}

// ------------------------------------------------------------------ hooks
function stripOurTools(tools) {
  if (!tools || typeof tools !== "object") return
  for (const name of TOOL_NAMES) {
    if (name in tools) delete tools[name]
  }
}

function ensureOurTools(tools) {
  if (!tools || typeof tools !== "object") return
  for (const name of TOOL_NAMES) {
    if (!(name in tools)) tools[name] = { description: TOOL_DEFS[name].description, input: TOOL_DEFS[name].input }
  }
}

function onPrompt(cfg, sh, ev) {
  try {
    const sid = ev?.sessionID
    if (!sid) return
    const run = sh.runs.get(sid)
    if (!run) return // sessao nunca invocou /persistent: nao toca
    if (run.state === "active") {
      // steer, retomada apos interrupcao ou o proprio prompt do comando /persistent: nao renova
      if (run.suspended) {
        run.suspended = false
        touch(cfg, sh, run)
      }
      return
    }
    // run terminou (done/incomplete), modo ainda ligado: turno novo do usuario renova a janela
    const text = String(ev?.prompt?.text ?? "").trim()
    if (!text) return
    startRun(cfg, sh, sid, {
      objective: text,
      durationS: run.duration_s || cfg.defaultDurationS,
      reason: "turn_start",
    })
  } catch (e) {
    log(cfg, `hook prompt: ${e?.message || e}`)
  }
}

function onContext(cfg, sh, ev) {
  try {
    const sid = ev?.sessionID
    const run = sid ? sh.runs.get(sid) : null
    if (!run) {
      stripOurTools(ev?.tools)
      return
    }
    const now = Date.now()
    run.steps = (run.steps || 0) + 1
    if (run.state === "active" && now >= run.deadline) expireRun(cfg, sh, run)

    if (Array.isArray(ev.system)) ev.system.push({ type: "text", text: buildStaticBlock(run) })

    const deadlineWrapup = run.state === "incomplete" && run.reason === "reasoning_deadline_exceeded"
    if (deadlineWrapup) {
      // no proximo passo apos o corte: sem ferramentas, so o relatorio final
      if (!run.wrapup_sent) run.wrapup_sent = true
      if (ev.tools && typeof ev.tools === "object") {
        for (const key of Object.keys(ev.tools)) delete ev.tools[key]
      }
    } else {
      ensureOurTools(ev.tools)
    }

    if (Array.isArray(ev.messages)) {
      ev.messages.push({ role: "user", content: [{ type: "text", text: buildReminder(run, now) }] })
    }

    if (ev.model?.id) run.model = String(ev.model.id).slice(0, 200)
    if (ev.model?.providerID) run.provider = String(ev.model.providerID).slice(0, 200)
    if (ev.agent) run.agent = String(ev.agent).slice(0, 200)
    touch(cfg, sh, run)
  } catch (e) {
    log(cfg, `hook context: ${e?.message || e}`)
  }
}

function onCompaction(cfg, sh, ev) {
  try {
    stripOurTools(ev?.tools)
    const sid = ev?.sessionID
    const run = sid ? sh.runs.get(sid) : null
    if (!run) return
    if (Array.isArray(ev.system)) ev.system.push({ type: "text", text: buildCompactionGuidance(run) })
  } catch (e) {
    log(cfg, `hook compaction: ${e?.message || e}`)
  }
}

function onGenerate(cfg, sh, ev) {
  try {
    stripOurTools(ev?.tools)
  } catch (e) {
    log(cfg, `hook generate: ${e?.message || e}`)
  }
}

async function onIdleInner(ctx, cfg, sh, ev) {
  const sid = ev?.sessionID
  const run = sid ? sh.runs.get(sid) : null
  if (!run) return // sessao que nao invocou o modo: nao toca

  // trabalho proprio ainda rodando (shell, subagente, codemode): espera; o hook roda de novo quando acabar
  const own = Array.isArray(ev.background) ? ev.background.filter((b) => b && b.sessionID === sid) : []
  if (own.length) return

  const now = Date.now()
  if (run.state === "active" && now >= run.deadline) expireRun(cfg, sh, run)

  // dois hooks de idle (instancias do plugin na mesma pasta) nao podem admitir duas continuacoes do mesmo passo
  if (run.state === "active" && !run.suspended && run.last_continue_step === (run.steps || 0)) return

  const captured = await captureLastAnswer(ctx, sid)
  if (run.state === "active" && Date.now() >= run.deadline) expireRun(cfg, sh, run)

  if (run.state === "active") {
    if (run.suspended) {
      touch(cfg, sh, run)
      return
    }
    if (captured?.text) addResult(cfg, run, { kind: "attempt", text: captured.text, tools: captured.tools })
    const ok = await admitContinuation(cfg, sh, ctx, run, "idle", "persistent-reasoning: automatic continuation")
    if (!ok) scheduleRetry(cfg, sh, run)
    return
  }

  // done / incomplete: guarda a resposta final uma vez, sem continuar
  if (!run.final_captured) {
    run.final_captured = true
    if (captured?.text) addResult(cfg, run, { kind: "final", text: captured.text, tools: captured.tools })
    touch(cfg, sh, run)
  }
}

async function onIdle(ctx, cfg, sh, ev) {
  const sid = ev?.sessionID
  if (!sid || !sh.runs.has(sid)) return
  if (sh.idleBusy.has(sid)) return
  sh.idleBusy.add(sid)
  try {
    await onIdleInner(ctx, cfg, sh, ev)
  } catch (e) {
    log(cfg, `hook idle: ${e?.message || e}`)
  } finally {
    sh.idleBusy.delete(sid)
  }
}

// ------------------------------------------------------------------ ferramentas
function toolClock(cfg, sh, sid) {
  const run = sh.runs.get(sid)
  const now = Date.now()
  const lines = [`now_utc: ${new Date(now).toISOString()}`]
  if (!run) {
    lines.push(`persistent_mode: off`)
    return { content: lines.join("\n") }
  }
  lines.push(
    `deadline_utc: ${new Date(run.deadline).toISOString()}`,
    `remaining_s: ${Math.max(0, Math.round((run.deadline - now) / 1000))}`,
    `remaining: ${formatRemaining(run.deadline - now)}`,
    `run_state: ${run.state}`,
    `run_reason: ${run.reason}`,
    `steps: ${run.steps || 0}`,
    `auto_continuations: ${run.attempts || 0}`,
  )
  return { content: lines.join("\n") }
}

function toolNote(cfg, sh, sid, input) {
  const run = sh.runs.get(sid)
  if (!run) return { content: "No persistent-reasoning run for this session; note not saved." }
  const text = String(input?.text ?? "").trim()
  if (!text) return { content: "Note text is empty; nothing saved." }
  addNote(cfg, run, text)
  touch(cfg, sh, run)
  return {
    content: `Note saved in the persistent journal (${run.notes.length} note(s), ${notesChars(run)} chars). It is included in every following step.`,
  }
}

function toolDone(cfg, sh, sid, input) {
  const run = sh.runs.get(sid)
  if (!run) return { content: "No persistent-reasoning run for this session; nothing marked done." }
  if (run.state === "done") return { content: "Objective was already marked as done. Write the final answer to the user now." }
  if (run.state !== "active") {
    return { content: `The persistent run is not active (state: ${run.state}); persistent_done was ignored.` }
  }
  const summary = String(input?.summary ?? "").trim()
  const evidence = String(input?.evidence ?? "").trim()
  if (!summary) return { content: "summary is required: describe concisely what was achieved." }
  clearT(sh, `retry:${run.run_id}`)
  clearT(sh, `deadline:${run.run_id}`)
  clearT(sh, `resume:${run.run_id}`)
  run.state = "done"
  run.reason = "satisfied"
  run.ended_at = Date.now()
  run.suspended = false
  run.final_captured = false
  addResult(cfg, run, { kind: "done", text: summary, evidence })
  touch(cfg, sh, run)
  log(cfg, `objetivo concluido em ${sidTag(sid)} (run ${run.run_id})`)
  return {
    content:
      "Objective recorded as achieved (done). Stop starting new work and write the final answer to the user now, citing the evidence. Do not call more tools.",
  }
}

async function registerTools(ctx, cfg, sh) {
  await ctx.tool.transform((editor) => {
    editor.add({
      name: "persistent_clock",
      description: TOOL_DEFS.persistent_clock.description,
      input: TOOL_DEFS.persistent_clock.input,
      options: { codemode: false },
      execute: async (_input, context) => {
        try {
          return toolClock(cfg, sh, context?.sessionID)
        } catch (e) {
          log(cfg, `tool persistent_clock: ${e?.message || e}`)
          return { content: "persistent_clock failed" }
        }
      },
    })
    editor.add({
      name: "persistent_note",
      description: TOOL_DEFS.persistent_note.description,
      input: TOOL_DEFS.persistent_note.input,
      options: { codemode: false },
      execute: async (input, context) => {
        try {
          return toolNote(cfg, sh, context?.sessionID, input)
        } catch (e) {
          log(cfg, `tool persistent_note: ${e?.message || e}`)
          return { content: "persistent_note failed" }
        }
      },
    })
    editor.add({
      name: "persistent_done",
      description: TOOL_DEFS.persistent_done.description,
      input: TOOL_DEFS.persistent_done.input,
      options: { codemode: false },
      execute: async (input, context) => {
        try {
          return toolDone(cfg, sh, context?.sessionID, input)
        } catch (e) {
          log(cfg, `tool persistent_done: ${e?.message || e}`)
          return { content: "persistent_done failed" }
        }
      },
    })
  })
}

async function registerCommand(ctx, cfg, sh) {
  await ctx.command.transform((editor) => {
    editor.add({
      name: "persistent",
      description: COMMAND_HELP,
      execute: async ({ sessionID, prompt, delivery }) => {
        try {
          const parsed = parsePersistentCommand(prompt?.text || "")
          if (parsed.action === "help") {
            log(cfg, `comando /persistent sem objetivo: ${COMMAND_HELP}`)
            return
          }
          if (parsed.action === "off") {
            stopRun(cfg, sh, sessionID, "stopped")
            return
          }
          if (parsed.action === "extend") {
            const run = sh.runs.get(sessionID)
            if (!run) {
              log(cfg, `extend sem run em ${sidTag(sessionID)}`)
              return
            }
            extendRun(cfg, sh, run, parsed.durationS)
            const info = await sessionInfo(ctx, sessionID)
            if (info && !(info.time && info.time.busy)) {
              await admitContinuation(cfg, sh, ctx, run, "after extend", "persistent-reasoning: resume after extend")
            }
            return
          }
          // start: novo run (novo objetivo/janela) e prompt normal para o modelo
          const run = startRun(cfg, sh, sessionID, {
            objective: parsed.objective,
            durationS: parsed.durationS,
            reason: "activated",
          })
          await ctx.session.prompt({
            ...prompt,
            sessionID,
            text: parsed.objective,
            delivery,
            metadata: { ...(prompt?.metadata || {}), persistent: { runId: run.run_id, start: true } },
          })
        } catch (e) {
          log(cfg, `comando /persistent: ${e?.message || e}`)
        }
      },
    })
  })
}

// ------------------------------------------------------------------ setup
function subscribeEvents(ctx, cfg, sh, controller) {
  ;(async () => {
    try {
      for await (const ev of ctx.event.subscribe({
        types: ["session.execution.failed", "session.execution.interrupted"],
        signal: controller.signal,
      })) {
        try {
          handleEvent(ev, cfg, sh)
        } catch (e) {
          log(cfg, `evento ${ev?.type}: ${e?.message || e}`)
        }
      }
    } catch (e) {
      if (!controller.signal.aborted) log(cfg, `assinatura de eventos terminou: ${e?.message || e}`)
    }
  })()
}

export default {
  id: "persistent-reasoning",
  async setup(ctx) {
    const cfg = settingsFromEnv()
    if (!cfg.enabled) {
      log(cfg, "desligado (PERSISTENT=0)")
      return
    }
    const sh = sharedFor(cfg.stateDir)
    sh.ctx = ctx
    loadState(cfg, sh)

    const hook = async (name, fn) => {
      try {
        const p = ctx.session.hook(name, fn)
        if (p && typeof p.catch === "function") {
          p.catch((e) => log(cfg, `hook ${name} indisponivel: ${e?.message || e}`))
        }
        await p
      } catch (e) {
        log(cfg, `hook ${name} indisponivel: ${e?.message || e}`)
      }
    }
    await hook("prompt", (ev) => onPrompt(cfg, sh, ev))
    await hook("context", (ev) => onContext(cfg, sh, ev))
    await hook("compaction", (ev) => onCompaction(cfg, sh, ev))
    await hook("generate", (ev) => onGenerate(cfg, sh, ev))
    await hook("experimental.idle", (ev) => onIdle(ctx, cfg, sh, ev))

    try {
      await registerTools(ctx, cfg, sh)
    } catch (e) {
      log(cfg, `registro de tools: ${e?.message || e}`)
    }
    try {
      await registerCommand(ctx, cfg, sh)
    } catch (e) {
      log(cfg, `registro do comando: ${e?.message || e}`)
    }

    const controller = new AbortController()
    if (ctx.event && typeof ctx.event.subscribe === "function") subscribeEvents(ctx, cfg, sh, controller)
    else log(cfg, "event.subscribe indisponivel: sem retry em falha de execucao")
    scheduleResume(cfg, sh)
    log(cfg, `carregado (${sidTag(ctx.location?.directory || "?")}; estado em ${cfg.stateDir}; orquestrador ${cfg.orqUrl || "desligado"})`)
    return () => {
      try {
        controller.abort()
      } catch {}
    }
  },
}
