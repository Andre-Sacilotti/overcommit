import test from "node:test"
import assert from "node:assert/strict"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"
import http from "node:http"
import {
  default as plugin,
  parseDuration,
  parsePersistentCommand,
  settingsFromEnv,
  mirrorPayload,
  resetShared,
} from "./index.js"

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

function freshDir(name) {
  return fs.mkdtempSync(path.join(os.tmpdir(), `persistent-${name}-`))
}

function makeCtx() {
  const hooks = new Map()
  const tools = {}
  const commands = {}
  const calls = { synthetic: [], prompt: [], get: [], context: [] }
  let nextMessages = []
  let info = { time: { busy: false } }
  const queue = []
  const waiters = []
  const requestedTypes = []
  let signalRef = null
  let started = 0
  let aborted = false

  function pushEvent(ev) {
    const w = waiters.shift()
    if (w) w(ev)
    else queue.push(ev)
  }
  function abort() {
    aborted = true
    while (waiters.length) waiters.shift()(null)
  }

  const ctx = {
    location: { directory: "/tmp/test" },
    session: {
      hook: async (name, cb) => {
        if (!hooks.has(name)) hooks.set(name, [])
        hooks.get(name).push(cb)
        return { dispose: async () => {} }
      },
      synthetic: async (input) => {
        calls.synthetic.push(input)
        return { id: "syn-" + calls.synthetic.length, sessionID: input.sessionID, type: "synthetic" }
      },
      prompt: async (input) => {
        calls.prompt.push(input)
        return { id: "msg-" + calls.prompt.length, sessionID: input.sessionID, type: "user" }
      },
      get: async (input) => {
        calls.get.push(input)
        return { id: input.sessionID, ...info }
      },
      context: async (input) => {
        calls.context.push(input)
        return { data: nextMessages }
      },
    },
    tool: {
      transform: async (cb) => {
        cb({
          add: (tool) => {
            tools[tool.name] = tool
          },
          list: () => Object.values(tools),
          get: (id) => tools[id],
          update: () => {},
          remove: (id) => delete tools[id],
          namespace: () => {},
        })
      },
    },
    command: {
      transform: async (cb) => {
        cb({
          add: (command) => {
            commands[command.name] = command
          },
        })
      },
    },
    event: {
      subscribe: ({ signal, types } = {}) => {
        signalRef = signal
        requestedTypes.push(...(types || []))
        const wake = () => abort()
        if (signal) {
          if (signal.aborted) aborted = true
          signal.addEventListener("abort", wake, { once: true })
        }
        return {
          [Symbol.asyncIterator]() {
            started++
            return {
              next() {
                if (queue.length) return Promise.resolve({ value: queue.shift(), done: false })
                if (aborted) return Promise.resolve({ value: undefined, done: true })
                return new Promise((resolve) => {
                  waiters.push((ev) => {
                    if (ev === null) resolve({ value: undefined, done: true })
                    else resolve({ value: ev, done: false })
                  })
                })
              },
              return: async () => ({ value: undefined, done: true }),
            }
          },
        }
      },
    },
  }

  return {
    ctx,
    hooks,
    tools,
    commands,
    calls,
    requestedTypes,
    setMessages(messages) {
      nextMessages = messages
    },
    setInfo(next) {
      info = next
    },
    pushEvent,
    async hook(name, ev) {
      const list = hooks.get(name) || []
      for (const cb of list) await cb(ev)
    },
    async tool(name, input, sessionID) {
      return tools[name].execute(input, { sessionID })
    },
    async command(text, sessionID) {
      return commands.persistent.execute({ sessionID, prompt: { text }, delivery: "steer" })
    },
    abort,
  }
}

async function start(env = {}) {
  const dir = env.PERSISTENT_STATE_DIR || freshDir("state")
  const previous = {}
  const full = {
    PERSISTENT: "1",
    PERSISTENT_STATE_DIR: dir,
    PERSISTENT_LOG: path.join(dir, "plugin.log"),
    PERSISTENT_ORQ_URL: "",
    PERSISTENT_SAVE_MS: "0",
    PERSISTENT_MIRROR_MS: "0",
    PERSISTENT_RETRY_MS: "20",
    PERSISTENT_RESUME_MS: "100000",
    ...env,
  }
  for (const [k, v] of Object.entries(full)) {
    previous[k] = process.env[k]
    if (v === undefined) delete process.env[k]
    else process.env[k] = String(v)
  }
  resetShared(dir)
  const fake = makeCtx()
  const cleanup = await plugin.setup(fake.ctx)
  return {
    dir,
    fake,
    async stop() {
      try {
        cleanup?.()
      } catch {}
      fake.abort()
      resetShared(dir)
      for (const [k, v] of Object.entries(previous)) {
        if (v === undefined) delete process.env[k]
        else process.env[k] = v
      }
    },
  }
}

const SID = "ses_test_A"
const SID2 = "ses_test_B"

function ctxEvent(sid, extra = {}) {
  return {
    sessionID: sid,
    agent: "build",
    model: { id: "model-x", providerID: "local" },
    system: [{ type: "text", text: "base system" }],
    messages: [{ role: "user", content: [{ type: "text", text: "hello" }] }],
    tools: { read: { description: "r", input: {} }, ...extra.tools },
    options: {},
    ...extra,
  }
}

function idleEvent(sid, background = []) {
  return { sessionID: sid, background }
}

function assistantContext(text, tools = []) {
  return [
    { type: "user", content: [{ type: "text", text: "hello" }] },
    {
      type: "assistant",
      content: [
        ...tools.map((name) => ({ type: "tool", name })),
        { type: "text", text },
      ],
    },
  ]
}

function activeRun(env) {
  const sh = globalThis[Symbol.for(`persistent-reasoning/v1:${env.dir}`)]
  return sh
}

// ------------------------------------------------------------------ parse
test("parseDuration e parsePersistentCommand", () => {
  assert.equal(parseDuration("24h"), 86400)
  assert.equal(parseDuration("30m"), 1800)
  assert.equal(parseDuration("2h"), 7200)
  assert.equal(parseDuration("1.5h"), 5400)
  assert.equal(parseDuration("10s"), 10)
  assert.equal(parseDuration("2x"), null)
  assert.equal(parseDuration("0h"), null)
  assert.deepEqual(parsePersistentCommand("2h fix the bug"), { action: "start", durationS: 7200, objective: "fix the bug" })
  assert.deepEqual(parsePersistentCommand("fix the bug"), { action: "start", durationS: null, objective: "fix the bug" })
  assert.deepEqual(parsePersistentCommand("extend 30m"), { action: "extend", durationS: 1800, objective: "" })
  assert.deepEqual(parsePersistentCommand("extend"), { action: "extend", durationS: null, objective: "" })
  assert.equal(parsePersistentCommand("off").action, "off")
  assert.equal(parsePersistentCommand("").action, "help")
  assert.equal(parsePersistentCommand("2h").action, "help")
})

// ------------------------------------------------------------------ sessao intocada
test("sessao que nao invocou o modo nao e tocada", async () => {
  const env = await start()
  try {
    const { fake } = env
    assert.ok(fake.tools.persistent_clock && fake.tools.persistent_done && fake.tools.persistent_note)
    assert.ok(fake.commands.persistent)
    // context: ferramentas proprias somem, resto fica igual e na mesma ordem; system/messages intactos
    const tools = { edit: { description: "e", input: {} }, persistent_clock: { description: "x", input: {} }, read: { description: "r", input: {} }, persistent_done: { description: "x", input: {} } }
    const ev = ctxEvent(SID, { tools })
    const beforeOrder = Object.keys(ev.tools).filter((k) => !k.startsWith("persistent_"))
    await fake.hook("context", ev)
    assert.deepEqual(Object.keys(ev.tools), beforeOrder)
    assert.equal(ev.system.length, 1)
    assert.equal(ev.messages.length, 1)
    // prompt nao cria run, idle nao admite nada, evento de falha nao agenda nada
    await fake.hook("prompt", { sessionID: SID, messageID: "m1", prompt: { text: "oi" }, delivery: "steer" })
    await fake.hook("experimental.idle", idleEvent(SID))
    assert.equal(fake.calls.synthetic.length, 0)
    assert.equal(fake.calls.context.length, 0)
    const sh = activeRun(env)
    assert.equal(sh.runs.size, 0)
    assert.equal(sh.timers.size, 0)
    // ferramentas chamadas fora do modo nao quebram
    const clock = await fake.tool("persistent_clock", {}, SID)
    assert.match(clock.content, /persistent_mode: off/)
    const note = await fake.tool("persistent_note", { text: "x" }, SID)
    assert.match(note.content, /not saved/)
    const done = await fake.tool("persistent_done", { summary: "x" }, SID)
    assert.match(done.content, /nothing marked done/)
    // evento de falha para sessao sem run: ignorado e deduplicado
    fake.pushEvent({ id: "evt_1", type: "session.execution.failed", data: { sessionID: SID, error: { message: "boom" } } })
    await sleep(60)
    assert.equal(sh.timers.size, 0)
  } finally {
    await env.stop()
  }
})

// ------------------------------------------------------------------ comando e ciclo
test("comando /persistent inicia run e o prompt do proprio comando nao renova o prazo", async () => {
  const env = await start()
  try {
    const { fake } = env
    await fake.command("2h Fix the widget", SID)
    const sh = activeRun(env)
    const run = sh.runs.get(SID)
    assert.ok(run)
    assert.equal(run.state, "active")
    assert.equal(run.reason, "activated")
    assert.equal(run.objective, "Fix the widget")
    assert.equal(run.duration_s, 7200)
    assert.ok(Math.abs(run.deadline - (Date.now() + 7200 * 1000)) < 2000)
    assert.equal(fake.calls.prompt.length, 1)
    assert.equal(fake.calls.prompt[0].text, "Fix the widget")
    assert.equal(fake.calls.prompt[0].sessionID, SID)
    assert.equal(fake.calls.prompt[0].metadata.persistent.runId, run.run_id)
    // prompt hook do prompt do comando (run ativo) nao renova nem cria run novo
    const deadline = run.deadline
    const runId = run.run_id
    await fake.hook("prompt", { sessionID: SID, messageID: "m1", prompt: { text: "Fix the widget" }, metadata: fake.calls.prompt[0].metadata, delivery: "steer" })
    assert.equal(sh.runs.get(SID).deadline, deadline)
    assert.equal(sh.runs.get(SID).run_id, runId)
    // steer no meio tambem nao renova
    await fake.hook("prompt", { sessionID: SID, messageID: "m2", prompt: { text: "tambem corrige o teste" }, delivery: "steer" })
    assert.equal(sh.runs.get(SID).deadline, deadline)
    assert.equal(sh.runs.get(SID).objective, "Fix the widget")
    // persistiu em disco
    const saved = JSON.parse(fs.readFileSync(path.join(env.dir, "state.json"), "utf8"))
    assert.ok(saved.runs[SID])
    assert.equal(saved.runs[SID].run_id, runId)
    // sessao B continua sem run
    assert.equal(sh.runs.get(SID2), undefined)
  } finally {
    await env.stop()
  }
})

test("/persistent off remove o run e o modo; prompt depois nao cria nada", async () => {
  const env = await start()
  try {
    const { fake } = env
    await fake.command("1h objetivo", SID)
    await fake.command("off", SID)
    const sh = activeRun(env)
    assert.equal(sh.runs.get(SID), undefined)
    assert.equal(sh.timers.size, 0)
    await fake.hook("prompt", { sessionID: SID, messageID: "m1", prompt: { text: "outra coisa" }, delivery: "steer" })
    assert.equal(sh.runs.get(SID), undefined)
    // off sem run nao quebra
    await fake.command("off", SID)
    await fake.command("off", SID2)
  } finally {
    await env.stop()
  }
})

// ------------------------------------------------------------------ context hook
test("context injeta bloco estatico no system e lembrete na cauda, preservando o prefixo", async () => {
  const env = await start()
  try {
    const { fake } = env
    await fake.command("2h objetivo X", SID)
    const ev1 = ctxEvent(SID)
    await fake.hook("context", ev1)
    const run = activeRun(env).runs.get(SID)
    const static1 = ev1.system[ev1.system.length - 1].text
    assert.equal(ev1.system.length, 2)
    assert.match(static1, /<context key="persistent-reasoning">/)
    assert.match(static1, /objetivo X/)
    assert.match(static1, /Deadline \(UTC\): /)
    assert.match(static1, /persistent_done\(summary, evidence\)/)
    assert.equal(ev1.messages.length, 2)
    const reminder1 = ev1.messages[1].content[0].text
    assert.match(reminder1, /<persistent-runtime>/)
    assert.match(reminder1, /now_utc: /)
    assert.match(reminder1, /deadline_utc: /)
    assert.match(reminder1, /remaining: /)
    assert.match(reminder1, /run_state: active/)
    assert.match(reminder1, /notes_journal:\n\(empty\)/)
    assert.equal(ev1.tools.read.description, "r")
    assert.ok("persistent_clock" in ev1.tools && "persistent_done" in ev1.tools && "persistent_note" in ev1.tools)
    await sleep(5)
    const ev2 = ctxEvent(SID)
    await fake.hook("context", ev2)
    const static2 = ev2.system[ev2.system.length - 1].text
    assert.equal(static2, static1, "bloco estatico identico entre passos (cache de prefixo)")
    assert.deepEqual(ev2.messages[0], ev1.messages[0])
    assert.equal(ev1.messages[1].content[0].text, reminder1, "mensagem antiga intacta depois do segundo hook")
    assert.equal(ev2.messages.length, 2, "cada request tem o proprio lembrete na cauda")
    const reminder2 = ev2.messages[1].content[0].text
    assert.notEqual(reminder2, reminder1, "lembrete novo muda so na cauda")
    assert.equal(run.steps, 2)
    assert.equal(run.model, "model-x")
    assert.equal(run.provider, "local")
    assert.equal(run.agent, "build")
    // ferramentas proprias garantidas mesmo se o event.tools vier sem elas
    const ev3 = ctxEvent(SID, { tools: { read: { description: "r", input: {} } } })
    await fake.hook("context", ev3)
    assert.ok("persistent_clock" in ev3.tools && "persistent_done" in ev3.tools && "persistent_note" in ev3.tools)
  } finally {
    await env.stop()
  }
})

// ------------------------------------------------------------------ idle / continuacao
test("idle continua com mensagem sintetica, sem renovar prazo, e nao duplica", async () => {
  const env = await start()
  try {
    const { fake } = env
    await fake.command("2h objetivo", SID)
    const run = activeRun(env).runs.get(SID)
    const deadline = run.deadline
    await fake.hook("context", ctxEvent(SID))
    fake.setMessages(assistantContext("resultado intermediario 1", ["read"]))
    await fake.hook("experimental.idle", idleEvent(SID))
    assert.equal(fake.calls.synthetic.length, 1)
    assert.equal(fake.calls.synthetic[0].sessionID, SID)
    assert.match(fake.calls.synthetic[0].text, /Automatic continuation \(idle\)/)
    assert.match(fake.calls.synthetic[0].text, /does NOT renew the deadline/)
    assert.equal(run.deadline, deadline)
    assert.equal(run.attempts, 1)
    assert.equal(run.results.length, 1)
    assert.equal(run.results[0].kind, "attempt")
    assert.equal(run.results[0].text, "resultado intermediario 1")
    assert.deepEqual(run.results[0].tools, ["read"])
    // duplicata do mesmo idle (duas instancias do plugin) nao admite outra continuacao
    await fake.hook("experimental.idle", idleEvent(SID))
    assert.equal(fake.calls.synthetic.length, 1)
    // proximo passo: context incrementa steps; idle seguinte continua de novo
    await fake.hook("context", ctxEvent(SID))
    fake.setMessages(assistantContext("resultado intermediario 2"))
    await fake.hook("experimental.idle", idleEvent(SID))
    assert.equal(fake.calls.synthetic.length, 2)
    assert.equal(run.attempts, 2)
    assert.equal(run.deadline, deadline)
    // trabalho proprio em background segura a continuacao
    await fake.hook("context", ctxEvent(SID))
    await fake.hook("experimental.idle", idleEvent(SID, [{ kind: "subagent", sessionID: SID, childSessionID: "ses_child", agent: "x", description: "y" }]))
    assert.equal(fake.calls.synthetic.length, 2)
    // trabalho de descendente nao segura
    await fake.hook("experimental.idle", idleEvent(SID, [{ kind: "shell", sessionID: "ses_child", shellID: "s1", command: "x" }]))
    assert.equal(fake.calls.synthetic.length, 3)
  } finally {
    await env.stop()
  }
})

test("done encerra a continuacao; idle guarda a resposta final uma vez", async () => {
  const env = await start()
  try {
    const { fake } = env
    await fake.command("2h objetivo", SID)
    const run = activeRun(env).runs.get(SID)
    await fake.hook("context", ctxEvent(SID))
    const done = await fake.tool("persistent_done", { summary: "feito", evidence: "teste passou" }, SID)
    assert.match(done.content, /recorded as achieved/)
    assert.equal(run.state, "done")
    assert.equal(run.reason, "satisfied")
    assert.ok(run.ended_at)
    const doneResult = run.results.find((r) => r.kind === "done")
    assert.equal(doneResult.text, "feito")
    assert.equal(doneResult.evidence, "teste passou")
    // ja done: chamada repetida nao muda
    const again = await fake.tool("persistent_done", { summary: "de novo" }, SID)
    assert.match(again.content, /already marked as done/)
    // idle depois do done: nao continua; guarda final
    fake.setMessages(assistantContext("resposta final completa"))
    await fake.hook("experimental.idle", idleEvent(SID))
    assert.equal(fake.calls.synthetic.length, 0)
    assert.equal(run.final_captured, true)
    assert.equal(run.results.at(-1).kind, "final")
    assert.equal(run.results.at(-1).text, "resposta final completa")
    await fake.hook("experimental.idle", idleEvent(SID))
    assert.equal(run.results.filter((r) => r.kind === "final").length, 1)
    // turno novo do usuario (modo ainda ligado) renova com nova janela e novo run
    const oldId = run.run_id
    const before = Date.now()
    await fake.hook("prompt", { sessionID: SID, messageID: "m9", prompt: { text: "agora outra tarefa" }, delivery: "steer" })
    const fresh = activeRun(env).runs.get(SID)
    assert.notEqual(fresh.run_id, oldId)
    assert.equal(fresh.state, "active")
    assert.equal(fresh.reason, "turn_start")
    assert.equal(fresh.objective, "agora outra tarefa")
    assert.ok(fresh.deadline >= before + 7200 * 1000 - 50)
    assert.equal(fresh.results.length, 0)
    assert.equal(fresh.notes.length, 0)
  } finally {
    await env.stop()
  }
})

// ------------------------------------------------------------------ diario e relogio
test("persistent_note guarda diario, aparece no lembrete e e limitado; clock informa prazo", async () => {
  const env = await start()
  try {
    const { fake } = env
    await fake.command("2h objetivo", SID)
    const run = activeRun(env).runs.get(SID)
    const clock = await fake.tool("persistent_clock", {}, SID)
    assert.match(clock.content, /^now_utc: /m)
    assert.match(clock.content, /deadline_utc: /)
    assert.match(clock.content, /remaining: /)
    assert.match(clock.content, /run_state: active/)
    await fake.tool("persistent_note", { text: "tentativa 1: erro no teste X" }, SID)
    assert.equal(run.notes.length, 1)
    assert.equal(run.notes[0].text, "tentativa 1: erro no teste X")
    const empty = await fake.tool("persistent_note", { text: "  " }, SID)
    assert.match(empty.content, /nothing saved/)
    const ev = ctxEvent(SID)
    await fake.hook("context", ev)
    const reminder = ev.messages.at(-1).content[0].text
    assert.match(reminder, /tentativa 1: erro no teste X/)
    assert.match(reminder, /steps: 1; auto_continuations: 0/)
    // muitas notas grandes: diario fica limitado e antigas saem
    for (let i = 0; i < 5; i++) await fake.tool("persistent_note", { text: `nota ${i} ` + "x".repeat(3000) }, SID)
    const total = run.notes.reduce((n, x) => n + x.text.length, 0)
    assert.ok(total <= settingsFromEnv().maxNotesChars)
    assert.ok(run.notes.some((n) => n.text.startsWith("nota 4")))
    assert.ok(!run.notes.some((n) => n.text.startsWith("nota 0")))
  } finally {
    await env.stop()
  }
})

// ------------------------------------------------------------------ prazo
test("prazo vence: incomplete, sem continuacao, proximo passo vira relatorio sem ferramentas", async () => {
  const env = await start()
  try {
    const { fake } = env
    await fake.command("1s objetivo curto", SID)
    const run = activeRun(env).runs.get(SID)
    await fake.hook("context", ctxEvent(SID))
    const staticBefore = ctxEvent(SID)
    await fake.hook("context", staticBefore)
    const staticText = staticBefore.system.at(-1).text
    await sleep(1150)
    assert.equal(run.state, "incomplete")
    assert.equal(run.reason, "reasoning_deadline_exceeded")
    assert.ok(run.ended_at)
    // idle depois do prazo nao continua e guarda final
    fake.setMessages(assistantContext("relatorio do que deu"))
    await fake.hook("experimental.idle", idleEvent(SID))
    assert.equal(fake.calls.synthetic.length, 0)
    assert.equal(run.results.at(-1).kind, "final")
    // extend reabre com janela nova e manda continuacao (sessao ociosa)
    await fake.command("extend 5m", SID)
    assert.equal(run.state, "active")
    assert.equal(run.reason, "updated")
    assert.equal(run.wrapup_sent, false)
    assert.ok(run.deadline > Date.now() + 4 * 60 * 1000)
    assert.equal(fake.calls.synthetic.length, 1)
    // volta a vencer e agora context hook injeta o wrapup sem ferramentas
    run.deadline = Date.now() - 1
    const ev = ctxEvent(SID)
    await fake.hook("context", ev)
    assert.equal(run.state, "incomplete")
    assert.equal(run.wrapup_sent, true)
    assert.deepEqual(ev.tools, {})
    assert.match(ev.messages.at(-1).content[0].text, /deadline_reached: true/)
    assert.match(ev.system.at(-1).text, /objetivo curto/)
    // proximo passo depois do wrapup continua sem ferramentas
    const ev2 = ctxEvent(SID)
    await fake.hook("context", ev2)
    assert.deepEqual(ev2.tools, {})
    // novo prompt depois de incomplete abre janela nova
    await fake.hook("prompt", { sessionID: SID, messageID: "m1", prompt: { text: "nova tarefa" }, delivery: "steer" })
    const fresh = activeRun(env).runs.get(SID)
    assert.notEqual(fresh.run_id, run.run_id)
    assert.equal(fresh.state, "active")
    assert.equal(fresh.reason, "turn_start")
    assert.equal(fresh.objective, "nova tarefa")
  } finally {
    await env.stop()
  }
})

test("done antes do prazo nao vira incomplete depois", async () => {
  const env = await start()
  try {
    const { fake } = env
    await fake.command("1s curto", SID)
    const run = activeRun(env).runs.get(SID)
    await fake.tool("persistent_done", { summary: "ok" }, SID)
    await sleep(1150)
    assert.equal(run.state, "done")
    assert.equal(run.reason, "satisfied")
  } finally {
    await env.stop()
  }
})

// ------------------------------------------------------------------ interrupcao e falha
test("interrupcao manual suspende; nova mensagem ou extend retoma", async () => {
  const env = await start()
  try {
    const { fake } = env
    await fake.command("2h objetivo", SID)
    const run = activeRun(env).runs.get(SID)
    await fake.hook("context", ctxEvent(SID))
    fake.pushEvent({ id: "evt_int_1", type: "session.execution.interrupted", data: { sessionID: SID } })
    await sleep(20)
    assert.equal(run.suspended, true)
    // idle nao deve continuar suspenso
    await fake.hook("experimental.idle", idleEvent(SID))
    assert.equal(fake.calls.synthetic.length, 0)
    // extend retoma (sessao ociosa) e limpa suspended
    await fake.command("extend", SID)
    assert.equal(run.suspended, false)
    assert.equal(fake.calls.synthetic.length, 1)
    // interrompe de novo e nova mensagem do usuario limpa suspended (sem renovar)
    fake.pushEvent({ id: "evt_int_2", type: "session.execution.interrupted", data: { sessionID: SID } })
    await sleep(20)
    assert.equal(run.suspended, true)
    const deadline = run.deadline
    await fake.hook("prompt", { sessionID: SID, messageID: "m3", prompt: { text: "continua" }, delivery: "steer" })
    assert.equal(run.suspended, false)
    assert.equal(run.deadline, deadline)
  } finally {
    await env.stop()
  }
})

test("falha de execucao tenta de novo sem pausa, ate o prazo; deduplica evento", async () => {
  const env = await start({ PERSISTENT_RETRY_MS: "25" })
  try {
    const { fake } = env
    await fake.command("2h objetivo", SID)
    const run = activeRun(env).runs.get(SID)
    await fake.hook("context", ctxEvent(SID))
    const ev = { id: "evt_fail_1", type: "session.execution.failed", data: { sessionID: SID, error: { message: "provider caiu" } } }
    fake.pushEvent(ev)
    await sleep(10)
    assert.equal(run.last_error, "provider caiu")
    // duplicata do mesmo evento nao agenda duas vezes
    fake.pushEvent(ev)
    await sleep(60)
    assert.equal(fake.calls.synthetic.length, 1)
    assert.match(fake.calls.synthetic[0].text, /retry after execution failure/)
    assert.equal(run.attempts, 1)
    assert.equal(run.last_error, null)
    // segunda falha: tenta de novo (sem contador/pausa)
    await fake.hook("context", ctxEvent(SID))
    fake.pushEvent({ id: "evt_fail_2", type: "session.execution.failed", data: { sessionID: SID, error: { message: "outra" } } })
    await sleep(60)
    assert.equal(fake.calls.synthetic.length, 2)
    assert.equal(run.state, "active")
    // sessao ocupada: retry nao admite
    await fake.hook("context", ctxEvent(SID))
    fake.setInfo({ time: { busy: true } })
    fake.pushEvent({ id: "evt_fail_3", type: "session.execution.failed", data: { sessionID: SID, error: { message: "x" } } })
    await sleep(60)
    assert.equal(fake.calls.synthetic.length, 2)
    // sessao sem run: evento ignorado
    fake.pushEvent({ id: "evt_fail_b", type: "session.execution.failed", data: { sessionID: SID2 } })
    await sleep(40)
    assert.equal(activeRun(env).runs.get(SID2), undefined)
  } finally {
    await env.stop()
  }
})

// ------------------------------------------------------------------ compactacao
test("compaction mantem o prazo, orienta o resumo e esconde as ferramentas proprias", async () => {
  const env = await start()
  try {
    const { fake } = env
    await fake.command("2h objetivo", SID)
    const run = activeRun(env).runs.get(SID)
    const deadline = run.deadline
    await fake.tool("persistent_note", { text: "licao importante" }, SID)
    const ev = ctxEvent(SID, { tools: { read: { description: "r", input: {} }, persistent_clock: { description: "x", input: {} } }, mode: "compact" })
    await fake.hook("compaction", ev)
    assert.equal(run.deadline, deadline)
    assert.equal(ev.system.length, 2)
    assert.match(ev.system.at(-1).text, /persistent-reasoning-compaction/)
    assert.match(ev.system.at(-1).text, /licao importante/)
    assert.deepEqual(Object.keys(ev.tools), ["read"])
    // sessao sem run: so esconde as ferramentas proprias
    const ev2 = ctxEvent(SID2, { tools: { read: { description: "r", input: {} }, persistent_clock: { description: "x", input: {} } } })
    await fake.hook("compaction", ev2)
    assert.equal(ev2.system.length, 1)
    assert.deepEqual(Object.keys(ev2.tools), ["read"])
    // generate: esconde ferramentas proprias
    const ev3 = ctxEvent(SID, { tools: { persistent_done: { description: "x", input: {} }, read: { description: "r", input: {} } } })
    await fake.hook("generate", ev3)
    assert.deepEqual(Object.keys(ev3.tools), ["read"])
  } finally {
    await env.stop()
  }
})

// ------------------------------------------------------------------ persistencia / retomada
test("restart restaura runs, retoma run ativo ocioso e nao retoma interrompido nem vencido", async () => {
  const dir = freshDir("restart")
  const env1 = await start({ PERSISTENT_STATE_DIR: dir, PERSISTENT_RESUME_MS: "100000" })
  let runId
  try {
    await env1.fake.command("2h objetivo", SID)
    runId = activeRun(env1).runs.get(SID).run_id
  } finally {
    // salva antes de "cair"
    await env1.stop()
  }
  // estado em disco tem o run ativo
  const saved = JSON.parse(fs.readFileSync(path.join(dir, "state.json"), "utf8"))
  assert.equal(saved.runs[SID].run_id, runId)
  assert.equal(saved.runs[SID].state, "active")
  // "reinicia" com retomada rapida
  const env2 = await start({ PERSISTENT_STATE_DIR: dir, PERSISTENT_RESUME_MS: "25" })
  try {
    const sh = activeRun(env2)
    assert.equal(sh.runs.get(SID).run_id, runId)
    await sleep(120)
    assert.equal(env2.fake.calls.synthetic.length, 1)
    assert.match(env2.fake.calls.synthetic[0].text, /resuming active run after restart/)
    assert.equal(sh.runs.get(SID).attempts, 1)
  } finally {
    await env2.stop()
  }
  // interrompido antes de cair: nao retoma sozinho
  const dir3 = freshDir("restart-susp")
  const env3 = await start({ PERSISTENT_STATE_DIR: dir3 })
  try {
    await env3.fake.command("2h objetivo", SID)
    env3.fake.pushEvent({ id: "evt_i", type: "session.execution.interrupted", data: { sessionID: SID } })
    await sleep(20)
  } finally {
    await env3.stop()
  }
  const env4 = await start({ PERSISTENT_STATE_DIR: dir3, PERSISTENT_RESUME_MS: "25" })
  try {
    await sleep(120)
    assert.equal(env4.fake.calls.synthetic.length, 0)
    assert.equal(activeRun(env4).runs.get(SID).suspended, true)
  } finally {
    await env4.stop()
  }
  // vencido durante o downtime: marcado incomplete ao carregar, sem retomar
  const dir5 = freshDir("restart-exp")
  const env5 = await start({ PERSISTENT_STATE_DIR: dir5 })
  try {
    await env5.fake.command("1s objetivo", SID)
  } finally {
    await env5.stop()
  }
  await sleep(1100)
  const env6 = await start({ PERSISTENT_STATE_DIR: dir5, PERSISTENT_RESUME_MS: "25" })
  try {
    await sleep(100)
    const run = activeRun(env6).runs.get(SID)
    assert.equal(run.state, "incomplete")
    assert.equal(run.reason, "reasoning_deadline_exceeded")
    assert.equal(env6.fake.calls.synthetic.length, 0)
    // e o get da sessao nao importa: nem tentou
  } finally {
    await env6.stop()
  }
})

// ------------------------------------------------------------------ espelho
test("espelho envia hash da sessao, objetivo, notas, resultados e transicoes; falha nao atrapalha", async () => {
  const posts = []
  const server = http.createServer((req, res) => {
    let body = ""
    req.on("data", (c) => (body += c))
    req.on("end", () => {
      if (req.method === "POST" && req.url === "/api/persistent/upsert") {
        posts.push(JSON.parse(body))
        res.writeHead(200, { "content-type": "application/json" })
        res.end('{"ok":true}')
      } else {
        res.writeHead(404)
        res.end()
      }
    })
  })
  await new Promise((r) => server.listen(0, "127.0.0.1", r))
  const port = server.address().port
  const env = await start({ PERSISTENT_ORQ_URL: `http://127.0.0.1:${port}`, PERSISTENT_MIRROR_MS: "5" })
  try {
    const { fake } = env
    await fake.command("2h secreto objetivo", SID)
    await fake.hook("context", ctxEvent(SID))
    await fake.tool("persistent_note", { text: "nota do diario" }, SID)
    fake.setMessages(assistantContext("resultado parcial"))
    await fake.hook("experimental.idle", idleEvent(SID))
    await fake.tool("persistent_done", { summary: "concluido", evidence: "verificado" }, SID)
    fake.setMessages(assistantContext("resposta final"))
    await fake.hook("experimental.idle", idleEvent(SID))
    await sleep(120)
    assert.ok(posts.length >= 1)
    const last = posts.at(-1)
    assert.equal(last.state, "done")
    assert.equal(last.reason, "satisfied")
    assert.equal(last.session_hash.length, 8)
    assert.ok(!JSON.stringify(last).includes(SID), "id da sessao nunca vai no espelho")
    assert.equal(last.objective, "secreto objetivo")
    assert.equal(last.model, "model-x")
    assert.equal(last.provider, "local")
    assert.equal(last.steps, 1)
    assert.ok(last.notes.some((n) => n.text === "nota do diario"))
    assert.ok(last.results.some((r) => r.kind === "attempt" && r.text === "resultado parcial"))
    assert.ok(last.results.some((r) => r.kind === "done" && r.text === "concluido" && r.evidence === "verificado"))
    assert.ok(last.results.some((r) => r.kind === "final" && r.text === "resposta final"))
    assert.ok(typeof last.started_ts === "number" && typeof last.deadline_ts === "number")
    // off manda a linha stopped
    await fake.command("off", SID)
    await sleep(80)
    const stopped = posts.filter((p) => p.state === "stopped")
    assert.ok(stopped.length >= 1)
    assert.equal(stopped.at(-1).run_id, last.run_id)
    assert.ok(typeof stopped.at(-1).ended_ts === "number")
    // novo /persistent com run ativo fecha a linha antiga no espelho (superseded)
    await fake.command("2h run A", SID)
    const runA = activeRun(env).runs.get(SID)
    await fake.command("2h run B", SID)
    const runB = activeRun(env).runs.get(SID)
    assert.notEqual(runA.run_id, runB.run_id)
    await sleep(80)
    const sup = posts.filter((p) => p.run_id === runA.run_id && p.state === "stopped" && p.reason === "superseded")
    assert.equal(sup.length, 1)
    assert.ok(posts.some((p) => p.run_id === runB.run_id && p.state === "active"))
    // espelho fora do ar nao quebra o run
    const dead = await start({ PERSISTENT_ORQ_URL: "http://127.0.0.1:1", PERSISTENT_MIRROR_MS: "1", PERSISTENT_MIRROR_TIMEOUT_MS: "80" })
    try {
      await dead.fake.command("2h objetivo", SID)
      await dead.fake.hook("context", ctxEvent(SID))
      await sleep(150)
      assert.equal(activeRun(dead).runs.get(SID).state, "active")
    } finally {
      await dead.stop()
    }
  } finally {
    await env.stop()
    await new Promise((r) => server.close(r))
  }
})

test("PERSISTENT_SHARE_CONTENT=0 manda so metadados", async () => {
  const cfg = settingsFromEnv({ PERSISTENT_SHARE_CONTENT: "0", PERSISTENT_ORQ_URL: "" })
  const run = {
    session_id: "ses_x",
    run_id: "pr_1",
    state: "active",
    reason: "activated",
    objective: "segredo",
    duration_s: 60,
    started_at: 1000,
    updated_at: 2000,
    deadline: 61000,
    ended_at: null,
    steps: 2,
    attempts: 1,
    wrapup_sent: false,
    notes: [{ at: 1500, text: "nota" }],
    results: [{ at: 1600, kind: "attempt", text: "resultado" }],
    provider: "local",
    model: "m",
    agent: "build",
  }
  const full = mirrorPayload(settingsFromEnv({ PERSISTENT_ORQ_URL: "" }), run)
  assert.equal(full.objective, "segredo")
  assert.equal(full.notes[0].text, "nota")
  assert.equal(full.results[0].text, "resultado")
  const meta = mirrorPayload(cfg, run)
  assert.equal(meta.objective, "")
  assert.deepEqual(meta.notes, [])
  assert.deepEqual(meta.results, [])
  assert.equal(meta.state, "active")
  assert.equal(meta.steps, 2)
})

// ------------------------------------------------------------------ comando bordinhas
test("comando: ajuda, extend sem run, extend com sessao ocupada e start novo substitui o anterior", async () => {
  const env = await start()
  try {
    const { fake } = env
    await fake.command("", SID)
    await fake.command("2h", SID)
    assert.equal(activeRun(env).runs.get(SID), undefined)
    assert.equal(fake.calls.prompt.length, 0)
    await fake.command("extend", SID)
    assert.equal(activeRun(env).runs.get(SID), undefined)
    await fake.command("2h primeiro", SID)
    const first = activeRun(env).runs.get(SID)
    first.steps = 3
    await fake.command("30m segundo", SID)
    const second = activeRun(env).runs.get(SID)
    assert.notEqual(second.run_id, first.run_id)
    assert.equal(second.objective, "segundo")
    assert.equal(second.duration_s, 1800)
    assert.equal(second.steps, 0)
    assert.equal(fake.calls.prompt.length, 2)
    assert.equal(fake.calls.prompt[1].text, "segundo")
    // extend com sessao ocupada nao admite synthetic
    fake.setInfo({ time: { busy: true } })
    await fake.command("extend 10m", SID)
    assert.equal(fake.calls.synthetic.length, 0)
    assert.equal(second.duration_s, 600)
    // extend com sessao ociosa admite
    fake.setInfo({ time: { busy: false } })
    await fake.command("extend 10m", SID)
    assert.equal(fake.calls.synthetic.length, 1)
  } finally {
    await env.stop()
  }
})

test("PERSISTENT=0 desliga o plugin", async () => {
  const dir = freshDir("off")
  const prev = process.env.PERSISTENT
  process.env.PERSISTENT = "0"
  process.env.PERSISTENT_STATE_DIR = dir
  process.env.PERSISTENT_LOG = path.join(dir, "log")
  try {
    const fake = makeCtx()
    const cleanup = await plugin.setup(fake.ctx)
    assert.equal(fake.commands.persistent, undefined)
    assert.equal(fake.tools.persistent_clock, undefined)
    assert.equal(fake.hooks.size, 0)
    cleanup?.()
  } finally {
    if (prev === undefined) delete process.env.PERSISTENT
    else process.env.PERSISTENT = prev
  }
})
