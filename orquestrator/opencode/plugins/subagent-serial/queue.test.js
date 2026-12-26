import assert from "node:assert/strict"
import test from "node:test"

process.env.SUBAGENT_SERIAL_LOG = process.env.SUBAGENT_SERIAL_LOG || "/dev/null"
const { createQueue } = await import("./index.js")

const tick = () => new Promise((r) => setTimeout(r, 2))
function watch(promise) {
  const s = { passed: false }
  promise.then(() => (s.passed = true))
  return s
}
const ask = (q, root, top, sid = top) => watch(q.acquire({ root, top, sid }))

test("um por vez, em ordem de chegada; o pai nunca espera aqui", async () => {
  const told = []
  const q = createQueue({ max: 1, global: false, onFinished: async (s) => void told.push(...s) })
  const a = ask(q, "P", "a"), b = ask(q, "P", "b"), c = ask(q, "P", "c")
  await tick()
  assert.deepEqual([a.passed, b.passed, c.passed], [true, false, false])
  const a2 = ask(q, "P", "a") // os pedidos seguintes do filho da vez passam
  await tick()
  assert.equal(a2.passed, true)
  await q.ended("a", true)
  await tick()
  assert.deepEqual([b.passed, c.passed, told], [true, false, ["a"]])
  await q.ended("b", true)
  await q.ended("c", true)
  await tick()
  assert.deepEqual([c.passed, told, q.lanes.size], [true, ["a", "b", "c"], 0])
})

test("cada sessao principal tem a sua fila; com global, uma so", async () => {
  const q = createQueue({ max: 1, global: false })
  const a = ask(q, "P", "a"), x = ask(q, "Q", "x"), y = ask(q, "Q", "y")
  await tick()
  assert.deepEqual([a.passed, x.passed, y.passed], [true, true, false])
  const g = createQueue({ max: 1, global: true })
  const m = ask(g, "P", "a"), n = ask(g, "Q", "x")
  await tick()
  assert.deepEqual([m.passed, n.passed], [true, false])
})

test("o aviso do fim sai antes de o proximo passar", async () => {
  let release
  const q = createQueue({ max: 1, global: false, onFinished: () => new Promise((r) => (release = r)) })
  ask(q, "P", "a")
  const b = ask(q, "P", "b")
  const end = q.ended("a", true)
  await tick()
  assert.equal(b.passed, false)
  release()
  await end
  await tick()
  assert.equal(b.passed, true)
})

test("o filho que volta a trabalhar durante o aviso continua com a vez", async () => {
  let release
  const q = createQueue({ max: 1, global: false, onFinished: () => new Promise((r) => (release = r)) })
  ask(q, "P", "a")
  const b = ask(q, "P", "b")
  const end = q.ended("a", true)
  const again = ask(q, "P", "a")
  release()
  await end
  await tick()
  assert.deepEqual([again.passed, b.passed], [true, false])
  const end2 = q.ended("a", true)
  release()
  await end2
  await tick()
  assert.equal(b.passed, true)
})

test("interrompido: sai da fila sem passar a vez; o da vez interrompido nao e avisado", async () => {
  const told = []
  const q = createQueue({ max: 1, global: false, onFinished: async (s) => void told.push(...s) })
  ask(q, "P", "a")
  const b = ask(q, "P", "b"), c = ask(q, "P", "c")
  await q.ended("b", false)
  await tick()
  assert.deepEqual([b.passed, c.passed], [true, false]) // (a espera de `b` acaba: a execucao dele ja nao existe)
  await q.ended("a", false)
  await tick()
  assert.deepEqual([c.passed, told], [true, []])
})

test("um subagente do subagente roda na vez dele, e a vez dura ate a familia parar", async () => {
  const told = []
  const q = createQueue({ max: 1, global: false, onFinished: async (s) => void told.push(...s) })
  ask(q, "P", "a")
  const kid = ask(q, "P", "a", "a1"), b = ask(q, "P", "b")
  await tick()
  assert.deepEqual([kid.passed, b.passed], [true, false])
  await q.ended("a", true)
  await tick()
  assert.equal(b.passed, false)
  q.started("a", "a") // o resultado do neto acordou o filho
  await q.ended("a1", true)
  await tick()
  assert.equal(b.passed, false)
  await q.ended("a", true)
  await tick()
  assert.deepEqual([b.passed, told.sort()], [true, ["a", "a1"]])
})

test("dois por vez; e quem passa do tempo solta a fila", async () => {
  const q = createQueue({ max: 2, global: false })
  const s = ["a", "b", "c"].map((x) => ask(q, "P", x))
  await tick()
  assert.deepEqual(s.map((x) => x.passed), [true, true, false])
  const h = createQueue({ max: 1, global: false, maxHoldMs: 15 })
  ask(h, "P", "a")
  const b = ask(h, "P", "b")
  await new Promise((r) => setTimeout(r, 60))
  assert.equal(b.passed, true)
})

const quiet = () => new Promise((r) => setTimeout(r, 5))
test("o aviso lento de uma sessao principal nao solta dois filhos de outra", async () => {
  const told = []
  let release
  const q = createQueue({
    max: 1,
    global: false,
    onFinished: async (s) => {
      told.push(...s)
      if (s.includes("a")) await new Promise((r) => (release = r))
    },
  })
  ask(q, "P", "a")
  ask(q, "Q", "x")
  await quiet()
  const endA = q.ended("a", true)
  await q.ended("x", true) // a fila de Q esvazia enquanto o aviso de a ainda nao voltou
  const y = ask(q, "Q", "y")
  await quiet()
  release()
  await endA
  const z = ask(q, "Q", "z")
  await quiet()
  assert.deepEqual([y.passed, z.passed], [true, false])
  await q.ended("y", true)
  await quiet()
  assert.equal(z.passed, true)
  assert.deepEqual(told, ["a", "x", "y"])
})

test("um filho que volta e termina de novo durante o aviso nao solta dois", async () => {
  const gates = []
  const q = createQueue({ max: 1, global: false, onFinished: () => new Promise((r) => gates.push(r)) })
  ask(q, "P", "a")
  await quiet()
  const e1 = q.ended("a", true)
  q.started("a", "a")
  const e2 = q.ended("a", true)
  await quiet()
  gates[0]()
  await e1
  const b = ask(q, "P", "b")
  await quiet()
  gates[1]()
  await e2
  const c = ask(q, "P", "c")
  await quiet()
  assert.deepEqual([b.passed, c.passed], [true, false])
})

test("evento de fim perdido: a sessao parou, a fila anda e ninguem e avisado", async () => {
  const told = []
  const idle = new Map()
  const q = createQueue({
    max: 1,
    global: false,
    idleGraceMs: 20,
    onFinished: async (s) => void told.push(...s),
    untilIdle: (sid) => idle.get(sid)?.() ?? new Promise(() => {}),
  })
  let stopped
  const p = new Promise((r) => (stopped = r))
  idle.set("a", () => p)
  ask(q, "P", "a")
  const b = ask(q, "P", "b")
  await new Promise((r) => setTimeout(r, 60))
  assert.equal(b.passed, false) // a ainda roda
  stopped(true)
  await new Promise((r) => setTimeout(r, 60))
  assert.equal(b.passed, true)
  assert.deepEqual(told, [])
})

test("sem como saber se a sessao parou, vale o evento de fim", async () => {
  const q = createQueue({ max: 1, global: false, idleGraceMs: 5, untilIdle: async () => null })
  ask(q, "P", "a")
  const b = ask(q, "P", "b")
  await new Promise((r) => setTimeout(r, 40))
  assert.equal(b.passed, false)
  await q.ended("a", true)
  await quiet()
  assert.equal(b.passed, true)
})
