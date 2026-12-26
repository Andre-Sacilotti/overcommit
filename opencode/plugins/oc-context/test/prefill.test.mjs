// node --test test/prefill.test.mjs (from the plugin's folder)
import assert from "node:assert/strict"
import { test } from "node:test"
import {
	bar,
	createPoller,
	duration,
	loadedModel,
	modelBase,
	prefillLines,
	prefillView,
	resolveOptions,
} from "../prefill.js"

// a real reading, captured from coder-ink's /metrics (2026-11-29, a prompt read from scratch)
const LIVE = {
	state: "reading",
	queued: 0,
	active: 1,
	phase: "reading the prompt",
	prompt_tokens: 83845,
	prompt_read: 61440,
	prompt_total: 83845,
	generated: 0,
	elapsed_s: 100.7,
	tok_s: null,
	prefill_tok_s_mean: 634.9,
	prompt_reused: 0,
}
const STATUS = {
	state: "ready",
	current: "coder-ink",
	inflight: { "coder-ink": 1 },
	models: { "coder-ink": { tier: "worker", port: 18111 }, "coder-ink-v2": { port: 18114 } },
}

test("options: defaults, env, /v1 trimmed, bad URL ignored", () => {
	assert.equal(resolveOptions({}).url, "http://127.0.0.1:8080")
	assert.equal(resolveOptions({}).provider, "local")
	assert.equal(resolveOptions({ OC_CONTEXT_ORQ_URL: "http://10.0.0.2:9000/v1/" }).url, "http://10.0.0.2:9000")
	assert.equal(resolveOptions({ OC_CONTEXT_ORQ_URL: "ftp://x" }).url, "http://127.0.0.1:8080")
	assert.equal(resolveOptions({ OC_CONTEXT_ORQ_URL: "not a url" }).url, "http://127.0.0.1:8080")
	assert.equal(resolveOptions({ OC_CONTEXT_ORQ_PROVIDER: " orq " }).provider, "orq")
})

test("the loaded model and its port from the orquestrator's /status", () => {
	assert.deepEqual(loadedModel(STATUS), { model: "coder-ink", port: 18111, inflight: true })
	assert.deepEqual(loadedModel({ ...STATUS, inflight: {} }), { model: "coder-ink", port: 18111, inflight: false })
	assert.equal(loadedModel({ ...STATUS, current: null }), undefined)
	assert.equal(loadedModel({ ...STATUS, current: "nope" }), undefined)
	assert.equal(loadedModel(undefined), undefined)
	assert.equal(modelBase("http://127.0.0.1:8080", 18111), "http://127.0.0.1:18111")
})

test("a prompt read from scratch", () => {
	const v = prefillView(LIVE, "coder-ink")
	assert.equal(v.percent, 73)
	assert.equal(v.fromZero, true)
	assert.ok(Math.abs(v.rate - 61440 / 100.7) < 1e-9)
	assert.ok(Math.abs(v.etaS - (83845 - 61440) / (61440 / 100.7)) < 1e-9)
	const l = prefillLines(v, 12)
	assert.equal(l.percent, "73%")
	assert.equal(l.counts, "61.4K/83.8K")
	assert.equal(l.origin, "do zero")
	assert.equal(l.speed, "610 t/s · ~37s")
	assert.equal([...(l.barFilled + l.barEmpty)].length, 12)
})

test("a prompt with a cached prefix: the rate counts only what this request read", () => {
	const v = prefillView({ ...LIVE, prompt_read: 60000, prompt_reused: 56000, elapsed_s: 8 }, "coder-ink")
	assert.equal(v.fromZero, false)
	assert.equal(v.rate, 500)
	assert.equal(prefillLines(v).origin, "cache 56.0K")
	// nothing read yet past the cache: the engine's mean rate
	const w = prefillView({ ...LIVE, prompt_read: 56000, prompt_reused: 56000, elapsed_s: 0.4 }, "coder-ink")
	assert.equal(w.rate, 634.9)
})

test("no line when not reading or when the figures are missing", () => {
	assert.equal(prefillView({ ...LIVE, state: "generating" }), undefined)
	assert.equal(prefillView({ ...LIVE, state: "idle" }), undefined)
	assert.equal(prefillView({ ...LIVE, prompt_total: null }), undefined)
	assert.equal(prefillView({ ...LIVE, prompt_read: null }), undefined)
	assert.equal(prefillView(undefined), undefined)
	assert.equal(prefillLines(undefined), undefined)
	// no rate at all: no speed line
	const v = prefillView({ ...LIVE, prompt_read: 0, elapsed_s: 0, prefill_tok_s_mean: null })
	assert.equal(prefillLines(v).speed, undefined)
	assert.equal(v.percent, 0)
})

test("bar and duration", () => {
	assert.deepEqual(bar(0, 4), { filled: "", empty: "░░░░" })
	assert.deepEqual(bar(1, 4), { filled: "████", empty: "" })
	assert.deepEqual(bar(0.5, 4), { filled: "██", empty: "░░" })
	assert.deepEqual(bar(0.53, 4), { filled: "██▏", empty: "░" })
	for (let f = 0; f <= 1; f += 0.01) {
		const b = bar(f, 12)
		assert.equal([...(b.filled + b.empty)].length, 12, `width at ${f}`)
	}
	assert.equal(duration(35), "35s")
	assert.equal(duration(100), "1m40s")
	assert.equal(duration(3725), "1h02m")
})

// a fake fetch over the two endpoints, fake timers
function harness(routes) {
	const calls = []
	const timers = []
	const published = []
	const fetchImpl = async (url) => {
		calls.push(url)
		const r = routes(url)
		if (r instanceof Error) throw r
		return { ok: r.ok ?? true, status: r.status ?? 200, json: async () => r.body }
	}
	const opts = resolveOptions({})
	const poller = createPoller({
		opts,
		publish: (v) => published.push(v),
		fetchImpl,
		setTimer: (fn, ms) => {
			timers.push({ fn, ms })
			return timers.length
		},
		clearTimer: () => {},
	})
	const settle = () => new Promise((r) => setTimeout(r, 0))
	return { calls, timers, published, poller, settle }
}

test("poller: reading -> fast cycle, the model's /metrics on its port", async () => {
	const h = harness((url) =>
		url.endsWith("/status") ? { body: STATUS } : { body: { live: LIVE } },
	)
	h.poller.start()
	await h.settle()
	assert.deepEqual(h.calls, ["http://127.0.0.1:8080/status", "http://127.0.0.1:18111/metrics"])
	assert.equal(h.published.at(-1).percent, 73)
	assert.equal(h.timers.at(-1).ms, 1000)
	h.poller.stop()
	assert.equal(h.published.at(-1), undefined)
})

test("poller: nothing in flight -> no /metrics, slow cycle", async () => {
	const h = harness(() => ({ body: { ...STATUS, inflight: {} } }))
	h.poller.start()
	await h.settle()
	assert.deepEqual(h.calls, ["http://127.0.0.1:8080/status"])
	assert.equal(h.published.at(-1), undefined)
	assert.equal(h.timers.at(-1).ms, 2000)
	h.poller.stop()
})

test("poller: orquestrator down -> backoff, then back", async () => {
	let down = true
	const h = harness((url) => (down ? new Error("ECONNREFUSED") : url.endsWith("/status") ? { body: STATUS } : { body: { live: LIVE } }))
	h.poller.start()
	await h.settle()
	assert.equal(h.timers.at(-1).ms, 4000)
	h.timers.at(-1).fn()
	await h.settle()
	assert.equal(h.timers.at(-1).ms, 8000)
	h.timers.at(-1).fn()
	await h.settle()
	assert.equal(h.timers.at(-1).ms, 15000)
	down = false
	h.timers.at(-1).fn()
	await h.settle()
	assert.equal(h.published.at(-1).percent, 73)
	assert.equal(h.timers.at(-1).ms, 1000)
	h.poller.stop()
})

test("poller: a /metrics error (e.g. 401) hides the line without stopping", async () => {
	const h = harness((url) => (url.endsWith("/status") ? { body: STATUS } : { ok: false, status: 401, body: {} }))
	h.poller.start()
	await h.settle()
	assert.equal(h.published.at(-1), undefined)
	assert.equal(h.timers.length, 1)
	h.poller.stop()
})

test("poller: a stale cycle after stop() publishes nothing", async () => {
	let release
	const gate = new Promise((r) => (release = r))
	const h = harness(() => ({ body: STATUS }))
	const orig = h.poller
	// slow /status: stop while it is in flight
	const slow = createPoller({
		opts: resolveOptions({}),
		publish: (v) => h.published.push(v),
		fetchImpl: async () => {
			await gate
			return { ok: true, json: async () => ({ ...STATUS, inflight: {} }) }
		},
		setTimer: (fn, ms) => h.timers.push({ fn, ms }),
		clearTimer: () => {},
	})
	slow.start()
	slow.stop()
	const n = h.published.length
	release()
	await h.settle()
	await h.settle()
	assert.equal(h.published.length, n)
	assert.equal(h.timers.length, 0)
	void orig
})
