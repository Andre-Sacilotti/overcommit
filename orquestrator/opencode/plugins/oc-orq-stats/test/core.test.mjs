// Testes do núcleo (node --test test/). Sem rede real: o poller recebe um fetch falso e timers falsos.
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, join } from "node:path"
import test from "node:test"
import { fileURLToPath } from "node:url"
import {
	buildView,
	createPoller,
	fmtCompact,
	fmtPct,
	fmtRate,
	gauge,
	normalizeUrl,
	renderView,
	resolveOptions,
	spark,
	toPlain,
} from "../core.js"

const fx = join(dirname(fileURLToPath(import.meta.url)), "fixtures")
const load = (name) => JSON.parse(readFileSync(join(fx, name), "utf8"))
const status = load("status-ready.json")
const requests = load("requests.json").requests // do mais novo para o mais antigo, como o servidor
const summary = load("summary-1h.json")
const opts = resolveOptions({}, {})
const plain = (view, width = 37, o = opts, open = true) => toPlain(renderView(view, width, o, { open }))
const len = (s) => Array.from(s).length
const sumOf = (rows, key) => rows.reduce((a, r) => a + (typeof r[key] === "number" ? r[key] : 0), 0)

test("opções: padrões enxutos", () => {
	assert.equal(opts.url, "http://127.0.0.1:8080")
	assert.equal(opts.interval, 4)
	assert.equal(opts.summary, false) // /api/summary é caro no servidor: fica desligado
	assert.equal(opts.details, false)
	assert.equal(opts.offline, "show")
	assert.equal(opts.requests, 150)
})

test("opções: precedência opção > ambiente > padrão, e limites", () => {
	assert.equal(resolveOptions({}, { ORQ_URL: "10.0.0.5:9000/" }).url, "http://10.0.0.5:9000")
	assert.equal(resolveOptions({ url: "http://a:1" }, { ORQ_URL: "http://b:2" }).url, "http://a:1")
	assert.equal(resolveOptions({ url: "ftp://x" }, {}).url, "http://127.0.0.1:8080")
	assert.equal(resolveOptions({ interval: 0.1 }, {}).interval, 2)
	assert.equal(resolveOptions({}, { ORQ_STATS_INTERVAL: "9" }).interval, 9)
	assert.equal(resolveOptions({}, { ORQ_STATS_DETAILS: "1" }).details, true)
	assert.equal(resolveOptions({ details: false }, { ORQ_STATS_DETAILS: "1" }).details, false)
	assert.equal(resolveOptions({ summary: true }, {}).summary, true)
	assert.equal(resolveOptions({ offline: "hide" }, {}).offline, "hide")
	assert.equal(resolveOptions({ offline: "x" }, {}).offline, "show")
	assert.equal(normalizeUrl("  "), undefined)
	assert.equal(normalizeUrl("http://h:8080/v1"), "http://h:8080")
})

test("formatação pt-BR", () => {
	assert.equal(fmtRate(46.34), "46,3")
	assert.equal(fmtRate(284.4), "284")
	assert.equal(fmtRate(undefined), "—")
	assert.equal(fmtPct(84.6), "85%")
	assert.equal(fmtCompact(1_300_000), "1,3M")
	assert.equal(len(spark([1, 2, 3], 5)), 5)
	const g = gauge(50, 10)
	assert.equal(len(g.fill + g.track), 10)
	assert.equal(len(gauge(Number.NaN, 8).fill + gauge(Number.NaN, 8).track), 8)
})

test("visão: conectando e offline", () => {
	assert.equal(buildView({ connecting: true }, opts).kind, "connecting")
	const off = buildView({ status: undefined, error: "fetch failed", lastOkAt: 1000 }, opts, 8000)
	assert.equal(off.kind, "offline")
	assert.equal(off.agoS, 7)
	const text = plain(off).join("\n")
	assert.match(text, /offline/)
	assert.match(text, /127\.0\.0\.1:8080/)
})

test("visão: cache hit e tok/s saem dos pedidos do modelo carregado", () => {
	const view = buildView({ status, requests }, opts)
	assert.equal(view.kind, "ok")
	assert.equal(view.model, "coder-img")
	assert.equal(view.loaded, true)

	const mine = requests.filter((r) => r.model === "coder-img")
	const expectedHit = (100 * sumOf(mine, "cache_read_tokens")) / sumOf(mine, "prompt_tokens")
	assert.ok(Math.abs(view.hit - expectedHit) < 1e-9)

	const lastWithPrompt = mine.find((r) => (r.prompt_tokens ?? 0) > 0)
	assert.ok(Math.abs(view.lastHit - (100 * (lastWithPrompt.cache_read_tokens ?? 0)) / lastWithPrompt.prompt_tokens) < 1e-9)

	// gráfico do antigo para o novo; só tok/s positivo (pedido com erro não entra)
	const expectedDecode = mine.map((r) => r.decode_tps).filter((x) => typeof x === "number" && x > 0).reverse()
	assert.deepEqual(view.decode, expectedDecode)
	assert.ok(view.decode.length > 3)
})

test("visão: com resumo do servidor usa a taxa da janela", () => {
	const view = buildView({ status, requests, summary }, resolveOptions({ summary: true }, {}))
	assert.equal(view.hit, summary.models["coder-img"].cache_hit_rate)
	assert.equal(view.scopeText, `1h · ${summary.models["coder-img"].requests} ped`)
})

test("visão: sem modelo carregado cai no último modelo dos pedidos; sem nada, mensagem própria", () => {
	const idle = { ...status, current: null, state: "stopped", inflight: {} }
	const last = buildView({ status: idle, requests }, opts)
	assert.equal(last.loaded, false)
	assert.equal(last.model, requests[0].model)
	assert.match(plain(last).join("\n"), /\(último\)/)

	const none = buildView({ status: idle, requests: [] }, opts)
	assert.equal(none.model, undefined)
	assert.match(plain(none).join("\n"), /nenhum modelo carregado/)
})

test("visão: carga em andamento mostra a barra com o tempo típico", () => {
	const starting = { ...status, state: "starting", inflight: {}, recent_swaps: [{ to: "coder-img", ready_after_s: 50, at: "09:00:00" }] }
	const now = 1_000_000
	const timeline = [{ ts: now / 1000 - 20, model: "coder-img", state: "starting" }]
	const view = buildView({ status: starting, requests, timeline }, opts, now)
	assert.equal(view.transition.kind, "starting")
	assert.ok(Math.abs(view.transition.elapsedS - 20) < 1e-9)
	assert.equal(view.transition.typicalS, 50)
	assert.match(plain(view).join("\n"), /Loading/)
})

test("render: linhas padrão (Cache, Last Cache, Decode, Prefill) e nada além disso", () => {
	const view = buildView({ status, requests }, opts)
	const lines = plain(view)
	const labels = lines.slice(2).map((l) => l.slice(0, 10).trim()) // coluna de rótulo: 10 colunas
	assert.deepEqual(labels, ["Cache", "Last Cache", "Decode", "Prefill"])
	assert.match(lines[0], /^▼ Orquestrador/)
	assert.match(lines[1], /^coder-img/)
	assert.match(lines.join("\n"), /t\/s/)
	assert.doesNotMatch(lines.join("\n"), /Dist|entr|ttft/)
})

test("render: details acrescenta histograma, tokens e ttft/falhas", () => {
	const o = resolveOptions({ details: true }, {})
	const text = plain(buildView({ status, requests }, o), 37, o).join("\n")
	assert.match(text, /Dist/)
	assert.match(text, /entr\w* \S+ · cache \S+ · sa\S* \S+/) // a forma abreviada ("entr") entra em 37 colunas
	assert.match(text, /ttft/)
})

test("render: nenhuma linha passa da largura (37, 30, 26, 25 e abaixo do piso de 25)", () => {
	for (const o of [opts, resolveOptions({ details: true }, {})]) {
		const view = buildView({ status, requests }, o)
		for (const width of [37, 30, 26, 25, 10]) {
			for (const open of [true, false]) {
				for (const line of plain(view, width, o, open)) {
					assert.ok(len(line) <= Math.max(25, width),`largura ${width}, ${open ? "aberto" : "recolhido"}: "${line}" tem ${len(line)}`)
				}
			}
		}
	}
})

test("render: recolhido vira título + uma linha de resumo", () => {
	const lines = plain(buildView({ status, requests }, opts), 37, opts, false)
	assert.equal(lines.length, 2)
	assert.match(lines[0], /^▶ Orquestrador/)
	assert.match(lines[1], /^coder-img \d+% [\d,]+ t\/s$/)
})

// ---------------------------------------------------------------------------- poller

/** fetch falso: registra (url, método) e responde pelo caminho; `fail` faz tudo rejeitar. */
function harness(over = {}) {
	const calls = []
	const published = []
	const timers = []
	const state = { fail: false }
	const fetchImpl = async (url, init) => {
		calls.push({ url, method: init.method })
		if (state.fail) throw new Error("connect ECONNREFUSED")
		const path = url.replace("http://127.0.0.1:8080", "")
		const body = path.startsWith("/status")
			? status
			: path.startsWith("/api/requests")
				? { requests }
				: path.startsWith("/api/summary")
					? summary
					: path.startsWith("/api/timeline")
						? { timeline: [] }
						: undefined
		if (body === undefined) return { ok: false, status: 404, json: async () => ({}) }
		return { ok: true, status: 200, json: async () => body }
	}
	let clock = 1_000_000
	const poller = createPoller({
		opts: over.opts ?? opts,
		publish: (s) => published.push(s),
		fetchImpl,
		setTimer: (fn, ms) => {
			timers.push({ fn, ms })
			return timers.length
		},
		clearTimer: () => {},
		now: () => clock,
	})
	return { poller, calls, published, timers, state, advance: (ms) => (clock += ms) }
}
const settle = () => new Promise((resolve) => setTimeout(resolve, 15))

test("poller: só GET, /status + /api/requests, sem /api/summary por padrão", async () => {
	const h = harness()
	h.poller.start()
	await settle()
	assert.deepEqual(h.published[0], { connecting: true })
	const snap = h.published[h.published.length - 1]
	assert.equal(snap.status.current, "coder-img")
	assert.equal(snap.requests.length, requests.length)
	assert.ok(h.calls.every((c) => c.method === "GET"))
	assert.ok(h.calls.some((c) => c.url.endsWith("/api/requests?limit=150")))
	assert.ok(!h.calls.some((c) => c.url.includes("/api/summary")))
	assert.equal(h.timers.at(-1).ms, 4000)
	h.poller.stop()
})

test("poller: com summary busca o resumo uma vez e só repete após 15 s", async () => {
	const h = harness({ opts: resolveOptions({ summary: true }, {}) })
	h.poller.start()
	await settle()
	const summaries = () => h.calls.filter((c) => c.url.includes("/api/summary")).length
	assert.equal(summaries(), 1)
	h.advance(4000)
	h.timers.at(-1).fn()
	await settle()
	assert.equal(summaries(), 1)
	h.advance(12_000)
	h.timers.at(-1).fn()
	await settle()
	assert.equal(summaries(), 2)
	h.poller.stop()
})

test("poller: orquestrador fora do ar publica o erro e recua (8 s, 16 s, teto 20 s)", async () => {
	const h = harness()
	h.state.fail = true
	h.poller.start()
	await settle()
	let snap = h.published.at(-1)
	assert.equal(snap.status, undefined)
	assert.match(snap.error, /ECONNREFUSED/)
	assert.equal(h.timers.at(-1).ms, 8000)
	h.timers.at(-1).fn()
	await settle()
	assert.equal(h.timers.at(-1).ms, 16_000)
	h.timers.at(-1).fn()
	await settle()
	assert.equal(h.timers.at(-1).ms, 20_000)
	// volta: zera o recuo e publica de novo com dados
	h.state.fail = false
	h.timers.at(-1).fn()
	await settle()
	snap = h.published.at(-1)
	assert.equal(snap.status.current, "coder-img")
	assert.equal(h.timers.at(-1).ms, 4000)
	h.poller.stop()
})

test("poller: stop() não publica depois e start() de novo recomeça", async () => {
	const h = harness()
	h.poller.start()
	h.poller.stop()
	await settle()
	assert.equal(h.published.length, 1) // só o "conectando" do start()
	h.poller.start()
	await settle()
	assert.ok(h.published.at(-1).status)
	h.poller.stop()
})
