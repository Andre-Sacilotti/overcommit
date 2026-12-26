// oc-orq-stats: núcleo sem dependências (nenhum import de UI). Tudo aqui é função pura ou
// poller com fetch/timers injetáveis, para poder rodar e testar fora do opencode (node >= 18).
//
//   resolveOptions()  opções do plugin + variáveis de ambiente
//   createPoller()    polling leve do orquestrador (somente GET), sem acumular pedidos
//   buildView()       dados brutos -> modelo de visão (o que mostrar)
//   renderView()      modelo de visão + largura -> linhas de segmentos {t, r, b}
//
// A TUI (tui.tsx) só pinta os segmentos com as cores do tema; "r" é o papel da cor.

export const DEFAULT_URL = "http://127.0.0.1:8080"
export const WINDOWS = ["15m", "1h", "24h", "7d", "all"]
export const DEFAULTS = {
	url: DEFAULT_URL,
	interval: 4, // segundos entre ciclos de polling
	window: "1h", // janela do /api/summary (só com summary: true)
	points: 24, // máximo de pontos nos sparklines
	summary: false, // true: totais da janela via /api/summary (pesado no servidor: ~2 s a frio); false: só dos pedidos recentes
	details: false, // true: acrescenta "dist" (histograma), tokens e ttft/falhas; false: só cache e t/s
	histogram: true, // linha "dist" (só aparece com details: true)
	offline: "show", // "hide": esconde o bloco todo enquanto o orquestrador não responde
	timeout: 1500, // ms por requisição
	requests: 150, // quantos pedidos recentes ler em /api/requests (de todos os modelos)
}
const SUMMARY_EVERY_MS = 15_000 // o servidor guarda o /api/summary em cache por 15 s: perguntar mais cedo só repete
const BACKOFF_MAX_MS = 20_000

// --------------------------------------------------------------------------- opções

function num(value, fallback, min, max) {
	const n = typeof value === "string" && value.trim() !== "" ? Number(value) : value
	if (typeof n !== "number" || !Number.isFinite(n)) return fallback
	return Math.min(max, Math.max(min, n))
}

/** Booleano de opção (true/false) ou de ambiente ("1", "true", "on", "yes" / "0", "false", "off", "no"). */
function flag(option, envValue, fallback) {
	if (typeof option === "boolean") return option
	const text = typeof envValue === "string" ? envValue.trim().toLowerCase() : ""
	if (["1", "true", "on", "yes"].includes(text)) return true
	if (["0", "false", "off", "no"].includes(text)) return false
	return fallback
}

/** "127.0.0.1:8080", "http://host:8080/", "http://host:8080/v1" -> "http://host:8080". */
export function normalizeUrl(raw) {
	if (typeof raw !== "string" || !raw.trim()) return undefined
	let text = raw.trim()
	if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(text)) text = `http://${text}`
	try {
		const url = new URL(text)
		if (url.protocol !== "http:" && url.protocol !== "https:") return undefined
		const path = url.pathname.replace(/\/+$/, "").replace(/\/v1$/, "")
		return `${url.origin}${path}`
	} catch {
		return undefined
	}
}

/** Precedência: opção do plugin > variável de ambiente > padrão. */
export function resolveOptions(raw, env = {}) {
	const o = raw && typeof raw === "object" ? raw : {}
	const window = [o.window, env.ORQ_STATS_WINDOW].find((w) => WINDOWS.includes(w)) ?? DEFAULTS.window
	return {
		url: normalizeUrl(o.url) ?? normalizeUrl(env.ORQ_URL) ?? DEFAULTS.url,
		interval: num(o.interval ?? env.ORQ_STATS_INTERVAL, DEFAULTS.interval, 2, 60),
		window,
		points: Math.round(num(o.points, DEFAULTS.points, 6, 48)),
		summary: flag(o.summary, env.ORQ_STATS_SUMMARY, DEFAULTS.summary),
		details: flag(o.details, env.ORQ_STATS_DETAILS, DEFAULTS.details),
		histogram: o.histogram === undefined ? DEFAULTS.histogram : o.histogram !== false,
		offline: [o.offline, env.ORQ_STATS_OFFLINE].find((v) => v === "show" || v === "hide") ?? DEFAULTS.offline,
		timeout: num(o.timeout, DEFAULTS.timeout, 300, 10_000),
		requests: Math.round(num(o.requests, DEFAULTS.requests, 20, 500)),
	}
}

// --------------------------------------------------------------------------- formatação (pt-BR)

const dec = (n, digits) => n.toFixed(digits).replace(".", ",")

/** 950 -> "950", 12300 -> "12,3K", 1_200_000 -> "1,2M". */
export function fmtCompact(value) {
	if (typeof value !== "number" || !Number.isFinite(value)) return "—"
	const n = Math.abs(value)
	const sign = value < 0 ? "-" : ""
	if (n < 1000) return `${sign}${Math.round(n)}`
	const units = [
		["K", 1e3],
		["M", 1e6],
		["G", 1e9],
	]
	for (let i = 0; i < units.length; i++) {
		const [suffix, base] = units[i]
		const v = n / base
		const rounded = v < 100 ? Math.round(v * 10) / 10 : Math.round(v)
		if (rounded >= 1000 && i < units.length - 1) continue
		return `${sign}${dec(rounded, rounded % 1 === 0 ? 0 : 1)}${suffix}`
	}
	return String(value)
}

/** tok/s: 18,1 · 66,7 · 228 (sem casa decimal a partir de 100). */
export function fmtRate(value) {
	if (typeof value !== "number" || !Number.isFinite(value)) return "—"
	return value >= 100 ? String(Math.round(value)) : dec(value, 1)
}

export function fmtPct(value) {
	if (typeof value !== "number" || !Number.isFinite(value)) return "—"
	return `${Math.round(value)}%`
}

/** 0,25 -> "250ms", 8,7 -> "8,7s", 37 -> "37s", 185 -> "3m05s", 7300 -> "2h01m". */
export function fmtSecs(value) {
	if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return "—"
	if (value < 1) return `${Math.round(value * 1000)}ms`
	if (value < 10) return `${dec(value, 1)}s`
	if (value < 60) return `${Math.round(value)}s`
	if (value < 3600) {
		const m = Math.floor(value / 60)
		return `${m}m${String(Math.round(value - m * 60)).padStart(2, "0")}s`
	}
	const h = Math.floor(value / 3600)
	return `${h}h${String(Math.floor((value - h * 3600) / 60)).padStart(2, "0")}m`
}

// --------------------------------------------------------------------------- gráficos de texto

const BLOCKS = "▁▂▃▄▅▆▇█"
const EIGHTHS = " ▏▎▍▌▋▊▉" // fração horizontal de uma célula (0..7 oitavos)

const strlen = (s) => Array.from(s).length

/** Corta/preenche a direita até exatamente `width` colunas (todos os glifos usados têm largura 1). */
export function fit(text, width) {
	const chars = Array.from(text)
	if (chars.length > width) return chars.slice(0, Math.max(0, width - 1)).join("") + (width > 0 ? "…" : "")
	return text + " ".repeat(width - chars.length)
}

export function median(values) {
	const v = values.filter((x) => typeof x === "number" && Number.isFinite(x)).sort((a, b) => a - b)
	if (!v.length) return undefined
	const mid = v.length >> 1
	return v.length % 2 ? v[mid] : (v[mid - 1] + v[mid]) / 2
}

/**
 * Sparkline com os últimos `width` valores, o mais novo à direita. A escala vai de (max - amplitude)
 * até max, com amplitude mínima de 25% do máximo: série quase constante vira linha alta, não ruído.
 */
export function spark(values, width) {
	const v = values.slice(-width)
	if (!v.length || width <= 0) return " ".repeat(Math.max(0, width))
	const max = Math.max(...v)
	const min = Math.min(...v)
	const span = Math.max(max - min, max * 0.25)
	const chars = v.map((x) => {
		if (!(max > 0) || !(span > 0)) return BLOCKS[0]
		const idx = Math.round(((x - (max - span)) / span) * 7)
		return BLOCKS[Math.min(7, Math.max(0, idx))]
	})
	return " ".repeat(width - chars.length) + chars.join("")
}

/** Histograma de `bins` colunas entre min e max; devolve o texto e os limites. */
export function histogram(values, bins) {
	const v = values.filter((x) => typeof x === "number" && Number.isFinite(x))
	if (v.length < 2 || bins <= 0) return undefined
	const min = Math.min(...v)
	const max = Math.max(...v)
	const counts = new Array(bins).fill(0)
	for (const x of v) {
		const i = max === min ? bins >> 1 : Math.min(bins - 1, Math.floor(((x - min) / (max - min)) * bins))
		counts[i]++
	}
	const top = Math.max(...counts)
	const text = counts.map((c) => (c === 0 ? " " : BLOCKS[Math.max(0, Math.min(7, Math.ceil((c / top) * 8) - 1))])).join("")
	return { text, min, max }
}

/** Barra horizontal com resolução de 1/8 de célula: { fill, track } (os dois somam `width` colunas). */
export function gauge(pct, width) {
	const clamped = Math.min(100, Math.max(0, Number.isFinite(pct) ? pct : 0))
	const eighths = Math.round((clamped / 100) * width * 8)
	const full = Math.floor(eighths / 8)
	const part = eighths % 8
	return {
		fill: "█".repeat(full) + (part ? EIGHTHS[part] : ""),
		track: "░".repeat(Math.max(0, width - full - (part ? 1 : 0))),
	}
}

/** Faixa de cor do cache hit: >= 80 bom, >= 50 atenção, abaixo disso ruim. */
export function hitRole(pct) {
	if (!Number.isFinite(pct)) return "muted"
	return pct >= 80 ? "good" : pct >= 50 ? "warn" : "bad"
}

// --------------------------------------------------------------------------- modelo de visão

const sum = (rows, key) => rows.reduce((acc, r) => acc + (typeof r[key] === "number" ? r[key] : 0), 0)
const series = (rows, key) =>
	rows
		.map((r) => r[key])
		.filter((x) => typeof x === "number" && Number.isFinite(x) && x > 0)
		.reverse() // /api/requests vem do mais novo para o mais antigo; o gráfico vai do antigo ao novo

/** Quanto tempo o modelo costuma levar para carregar (último "ready_after_s" dele em recent_swaps). */
function typicalLoad(status, model) {
	const swaps = Array.isArray(status?.recent_swaps) ? status.recent_swaps : []
	for (let i = swaps.length - 1; i >= 0; i--) {
		if (swaps[i]?.to === model && typeof swaps[i].ready_after_s === "number") return swaps[i].ready_after_s
	}
	return undefined
}

/**
 * @param snap  {status, requests, summary, timeline, lastOkAt, error, connecting} do poller
 * @param opts  opções resolvidas
 * @param now   Date.now() em ms
 */
export function buildView(snap, opts, now = Date.now()) {
	const status = snap?.status
	if (!status) {
		if (snap?.connecting) return { kind: "connecting", url: opts.url }
		return {
			kind: "offline",
			url: opts.url,
			error: snap?.error,
			agoS: snap?.lastOkAt ? Math.max(0, (now - snap.lastOkAt) / 1000) : undefined,
		}
	}
	const requests = Array.isArray(snap.requests) ? snap.requests : []
	const loaded = typeof status.current === "string" && status.current !== ""
	const lastModel = requests.find((r) => r && r.model)?.model
	const model = loaded ? status.current : lastModel
	const state = typeof status.state === "string" ? status.state : "stopped"
	const inflight = model && status.inflight ? Number(status.inflight[model]) || 0 : 0
	const inflightAll = status.inflight ? Object.values(status.inflight).reduce((a, b) => a + (Number(b) || 0), 0) : 0
	const waiting = Array.isArray(status.waiting) ? status.waiting.length : 0

	const view = {
		kind: "ok",
		url: opts.url,
		state,
		loaded,
		model,
		inflight,
		inflightAll,
		waiting,
		idleS: typeof status.idle_s === "number" ? status.idle_s : undefined,
		window: opts.window,
	}
	if (!model) return view

	// carga em andamento: tempo decorrido (timeline) contra o tempo típico (recent_swaps)
	if (state === "starting" || state === "stopping") {
		const tl = Array.isArray(snap.timeline) ? snap.timeline : []
		const entry = [...tl].reverse().find((r) => r.model === status.current && r.state === state)
		view.transition = {
			kind: state,
			elapsedS: entry ? Math.max(0, now / 1000 - entry.ts) : undefined,
			typicalS: state === "starting" ? typicalLoad(status, status.current) : undefined,
		}
	}

	const mine = requests.filter((r) => r.model === model)
	const summaryModel = snap.summary?.models?.[model]
	const useSummary = !!summaryModel && (summaryModel.requests ?? 0) > 0
	const hasData = useSummary || mine.length > 0
	view.hasData = hasData
	view.requestsSeen = mine.length
	if (!hasData) return view

	// totais: da janela (resumo do servidor) ou, sem resumo, dos pedidos recentes lidos
	if (useSummary) {
		const m = summaryModel
		view.scope = opts.window
		view.scopeText = `${opts.window} · ${m.requests} ped`
		view.count = m.requests
		view.errors = m.errors ?? 0
		view.tokens = { input: m.prompt_tokens ?? 0, cache: m.cache_read_tokens ?? 0, output: m.completion_tokens ?? 0 }
		const base = m.cache_prompt_tokens ?? m.prompt_tokens ?? 0
		view.hit = base > 0 ? (typeof m.cache_hit_rate === "number" ? m.cache_hit_rate : (100 * (m.cache_read_tokens ?? 0)) / base) : undefined
		view.ttft = { p50: m.ttft_p50, p95: m.ttft_p95 }
		view.decodeP50 = m.decode_p50 ?? undefined
		view.prefillP50 = m.prefill_p50 ?? undefined
	} else {
		view.scope = "últ."
		view.scopeText = `últ. ${mine.length} ped`
		view.count = mine.length
		view.errors = mine.filter((r) => r.status !== "ok").length
		const input = sum(mine, "prompt_tokens")
		const cache = sum(mine, "cache_read_tokens")
		view.tokens = { input, cache, output: sum(mine, "completion_tokens") }
		view.hit = input > 0 ? (100 * cache) / input : undefined
		const ttfts = mine.map((r) => r.ttft_s).filter((x) => typeof x === "number")
		view.ttft = { p50: median(ttfts), p95: undefined }
		view.decodeP50 = median(series(mine, "decode_tps"))
		view.prefillP50 = median(series(mine, "prefill_tps"))
	}

	const lastWithPrompt = mine.find((r) => (r.prompt_tokens ?? 0) > 0)
	if (lastWithPrompt) {
		view.lastHit = (100 * (lastWithPrompt.cache_read_tokens ?? 0)) / lastWithPrompt.prompt_tokens
		view.lastPrompt = lastWithPrompt.prompt_tokens
		view.lastCache = lastWithPrompt.cache_read_tokens ?? 0
	}
	view.decode = series(mine, "decode_tps")
	view.prefill = series(mine, "prefill_tps")
	return view
}

// --------------------------------------------------------------------------- layout em segmentos

const LABEL_W = 10 // cabe "Last Cache"
const VALUE_W = 9
const MIN_WIDTH = LABEL_W + 1 + 4 + 1 + VALUE_W // 25: rótulo, espaço, gráfico mínimo (4), espaço, valor
const seg = (t, r, b) => (b ? { t, r, b: true } : r ? { t, r } : { t })
const lineLen = (segments) => segments.reduce((n, s) => n + strlen(s.t), 0)

/** Alinha duas pontas numa linha de `width` colunas; o último segmento da esquerda cede espaço. */
function spread(left, right, width) {
	const room = width - lineLen(right) - 1
	let l = left
	const over = lineLen(l) - room
	if (over > 0 && l.length) {
		l = l.map((s) => ({ ...s }))
		const last = l[l.length - 1]
		const chars = Array.from(last.t)
		last.t = chars.length > over ? chars.slice(0, chars.length - over - 1).join("") + "…" : ""
	}
	const gap = Math.max(1, width - lineLen(l) - lineLen(right))
	return [...l, seg(" ".repeat(gap)), ...right]
}

function stateChip(view) {
	if (view.kind === "offline") return { glyph: "⊘", text: "offline", role: "bad" }
	if (view.kind === "connecting") return { glyph: "◌", text: "conectando", role: "muted" }
	switch (view.state) {
		case "starting":
			return { glyph: "◐", text: "carregando", role: "warn" }
		case "stopping":
			return { glyph: "◑", text: "descarregando", role: "warn" }
		case "ready":
			return view.inflight > 0 || view.inflightAll > 0
				? { glyph: "●", text: view.inflightAll > 1 ? `em uso ×${view.inflightAll}` : "em uso", role: "info" }
				: { glyph: "●", text: view.idleS !== undefined ? `ocioso ${fmtSecs(view.idleS)}` : "ocioso", role: "good" }
		default:
			return { glyph: "○", text: "descarregado", role: "muted" }
	}
}

/** Linha "rótulo  gráfico  valor" com colunas fixas para alinhar tudo na vertical. */
function row(label, graphic, value, width, valueRole) {
	const gw = Math.max(4, width - LABEL_W - 1 - 1 - VALUE_W)
	const graphicSegs = graphic(gw)
	const pad = gw - lineLen(graphicSegs)
	return [
		seg(label.padEnd(LABEL_W), "muted"),
		seg(" "),
		...graphicSegs,
		seg(" ".repeat(Math.max(0, pad) + 1)),
		seg(value.padStart(VALUE_W), valueRole),
	]
}

function tokensLine(tokens, width) {
	const variants = [
		[["entrada", "cache", "saída"], " · "],
		[["entr", "cache", "saí"], " · "],
		[["ent", "cache", "saí"], "·"],
		[["e", "c", "s"], " "],
	]
	for (const [labels, sep] of variants) {
		const parts = [
			[labels[0], fmtCompact(tokens.input), "base"],
			[labels[1], fmtCompact(tokens.cache), "good"],
			[labels[2], fmtCompact(tokens.output), "info"],
		]
		const segments = []
		parts.forEach(([label, value, role], i) => {
			if (i) segments.push(seg(sep, "muted"))
			segments.push(seg(`${label} `, "muted"), seg(value, role))
		})
		if (lineLen(segments) <= width) return segments
	}
	return [seg(fit(`${fmtCompact(tokens.input)}/${fmtCompact(tokens.cache)}/${fmtCompact(tokens.output)}`, width), "base")]
}

function statsLine(view, width) {
	const segments = []
	const add = (...s) => segments.push(...s)
	if (view.ttft?.p50 !== undefined && view.ttft?.p50 !== null) {
		add(seg("ttft ", "muted"), seg(fmtSecs(view.ttft.p50), "base"))
		if (typeof view.ttft.p95 === "number") add(seg(" p95 ", "muted"), seg(fmtSecs(view.ttft.p95), "base"))
	}
	if (view.errors > 0) {
		if (segments.length) add(seg(" · ", "muted"))
		add(seg(`${view.errors} ${view.errors === 1 ? "falha" : "falhas"}`, "warn"))
	}
	if (lineLen(segments) > width) return [seg(fit(segments.map((s) => s.t).join(""), width), "muted")]
	return segments
}

/**
 * @returns {{ title: Seg[], body: Seg[][] }}  `title` é a linha clicável; `body` as demais.
 */
export function renderView(view, width, opts, { open = true } = {}) {
	const W = Math.max(MIN_WIDTH, width)
	const chip = stateChip(view)
	const caret = open ? "▼" : "▶"
	const queue = view.waiting > 0 ? [seg(` fila ${view.waiting}`, "warn")] : []
	const titleRight = [seg(chip.glyph + " ", chip.role), seg(chip.text, chip.role), ...queue]
	const title = spread([seg(`${caret} `, "muted"), seg("Orquestrador", "base", true)], titleRight, W)
	const body = []

	if (view.kind === "connecting") {
		body.push([seg(fit(`conectando a ${view.url}`, W), "muted")])
		return { title, body: open ? body : [] }
	}
	if (view.kind === "offline") {
		body.push([seg("orquestrador offline", "bad")])
		body.push([seg(fit(view.url.replace(/^https?:\/\//, ""), W), "muted")])
		body.push([
			seg(
				view.agoS !== undefined
					? `última resposta há ${fmtSecs(view.agoS)}; tentando de novo`
					: "sem resposta; tentando de novo",
				"muted",
			),
		])
		return { title, body: open ? body : [] }
	}

	// -- ok
	if (!view.model) {
		body.push([seg("nenhum modelo carregado", "muted")])
		body.push([seg("sem pedidos registrados", "muted")])
		return { title, body: open ? body : [] }
	}

	if (!open) {
		// recolhido: uma linha de resumo, no lugar do corpo
		const bits = [seg(view.model, "base")]
		if (view.hasData && view.hit !== undefined) bits.push(seg(` ${fmtPct(view.hit)}`, hitRole(view.hit)))
		const lastDecode = view.decode?.[view.decode.length - 1]
		if (lastDecode !== undefined) bits.push(seg(` ${fmtRate(lastDecode)} t/s`, "info"))
		return { title, body: [bits] }
	}

	const modelLabel = view.loaded ? view.model : `${view.model} (último)`
	const right = view.hasData ? [seg(view.scopeText, "muted")] : []
	body.push(spread([seg(modelLabel, view.loaded ? "base" : "muted", true)], right, W))

	if (view.transition) {
		const t = view.transition
		const label = t.kind === "starting" ? "Loading" : "Unloading"
		const known = t.elapsedS !== undefined
		const pct = known && t.typicalS ? Math.min(99, (100 * t.elapsedS) / t.typicalS) : undefined
		const value = known ? `${fmtSecs(t.elapsedS)}${t.typicalS ? ` /~${fmtSecs(t.typicalS)}` : ""}` : "…"
		body.push(
			row(
				label,
				(gw) => {
					if (pct === undefined) return [seg("▒".repeat(gw), "track")]
					const g = gauge(pct, gw)
					return [seg(g.fill, "warn"), seg(g.track, "track")]
				},
				value,
				W,
				"warn",
			),
		)
	}

	if (!view.hasData) {
		body.push([seg(opts.summary ? `sem dados na janela (${view.window})` : "sem pedidos recentes deste modelo", "muted")])
		return { title, body }
	}

	// cache hit: janela e último pedido
	const gaugeRow = (label, pct, detail) =>
		row(
			label,
			(gw) => {
				if (pct === undefined) return [seg("░".repeat(gw), "track")]
				const g = gauge(pct, gw)
				return [seg(g.fill, hitRole(pct)), seg(g.track, "track")]
			},
			pct === undefined ? "—" : detail ?? fmtPct(pct),
			W,
			pct === undefined ? "muted" : hitRole(pct),
		)
	body.push(gaugeRow("Cache", view.hit))
	if (view.lastHit !== undefined) body.push(gaugeRow("Last Cache", view.lastHit))

	// tok/s: sparklines dos últimos pedidos
	const sparkRow = (label, values, p50) => {
		if (!values.length) return row(label, () => [], p50 !== undefined ? `~${fmtRate(p50)} t/s` : "—", W, "muted")
		const last = values[values.length - 1]
		return row(label, (gw) => [seg(spark(values, Math.min(gw, opts.points)), "info")], `${fmtRate(last)} t/s`, W, "base")
	}
	body.push(sparkRow("Decode", view.decode, view.decodeP50))
	body.push(sparkRow("Prefill", view.prefill, view.prefillP50))

	if (!opts.details) return { title, body } // padrão: só cache e t/s

	if (opts.histogram && view.decode.length >= 4) {
		const gwOf = Math.max(4, W - LABEL_W - 1 - 1 - VALUE_W)
		const h = histogram(view.decode, Math.min(gwOf, 18))
		if (h) {
			const span = h.max - h.min
			const range = span >= 10 || h.max >= 100 ? `${Math.round(h.min)}–${Math.round(h.max)}` : `${fmtRate(h.min)}–${fmtRate(h.max)}`
			body.push(row("Dist", () => [seg(h.text, "info")], `${range} t/s`, W, "muted"))
		}
	}

	body.push(tokensLine(view.tokens, W))
	const stats = statsLine(view, W)
	if (stats.length) body.push(stats)
	return { title, body }
}

/** Texto puro das linhas (para testes e para o quadro de documentação). */
export function toPlain(rendered) {
	return [rendered.title, ...rendered.body].map((line) => line.map((s) => s.t).join(""))
}

// --------------------------------------------------------------------------- poller

/**
 * Polling somente-leitura. Um ciclo por vez (o próximo só é agendado quando o anterior termina),
 * cada requisição com timeout, recuo exponencial quando o orquestrador não responde.
 *
 * @param {{ opts: object, publish: (snap: object) => void, fetchImpl?: typeof fetch,
 *           setTimer?: Function, clearTimer?: Function, now?: () => number }} deps
 */
export function createPoller(deps) {
	const { opts, publish } = deps
	const fetchImpl = deps.fetchImpl ?? globalThis.fetch
	const setTimer = deps.setTimer ?? ((fn, ms) => setTimeout(fn, ms))
	const clearTimer = deps.clearTimer ?? ((t) => clearTimeout(t))
	const now = deps.now ?? Date.now

	let snap = { connecting: true }
	let timer
	let busyGen = -1 // geração do ciclo em andamento; um stop()/start() novo não espera o antigo drenar
	let stopped = true
	let generation = 0
	let failures = 0
	let summaryAt = 0
	let controller

	/** GET com timeout próprio; `outer` cancela tudo quando o poller para. */
	const getJson = async (path, outer, timeoutMs = opts.timeout) => {
		const ctl = new AbortController()
		const timeout = setTimeout(() => ctl.abort(), timeoutMs)
		const cancel = () => ctl.abort()
		outer.addEventListener("abort", cancel, { once: true })
		try {
			const response = await fetchImpl(`${opts.url}${path}`, {
				method: "GET", // só leitura: nunca POST/PUT/DELETE
				headers: { accept: "application/json" },
				signal: ctl.signal,
			})
			if (!response.ok) throw new Error(`HTTP ${response.status}`)
			return await response.json()
		} finally {
			clearTimeout(timeout)
			outer.removeEventListener("abort", cancel)
		}
	}

	async function tick() {
		if (stopped || busyGen === generation) return
		const gen = generation
		busyGen = gen
		controller = new AbortController()
		const { signal } = controller
		let delay = opts.interval * 1000
		try {
			const status = await getJson("/status", signal)
			if (gen !== generation) return
			const state = status?.state
			// /api/summary é caro no servidor (~2 s a frio): só com summary: true, e com folga de timeout
			const wantSummary = opts.summary && (now() - summaryAt >= SUMMARY_EVERY_MS || snap.summaryWindow !== opts.window)
			const [requests, summary, timeline] = await Promise.all([
				getJson(`/api/requests?limit=${opts.requests}`, signal).then((d) => d?.requests).catch(() => snap.requests),
				wantSummary
					? getJson(`/api/summary?window=${opts.window}`, signal, Math.max(opts.timeout, 8000)).catch(() => snap.summary)
					: opts.summary
						? snap.summary
						: undefined,
				state === "starting" || state === "stopping"
					? getJson("/api/timeline?minutes=15&limit=80", signal).then((d) => d?.timeline).catch(() => undefined)
					: undefined,
			])
			if (gen !== generation) return
			if (wantSummary) {
				summaryAt = now()
			}
			failures = 0
			snap = {
				status,
				requests,
				summary,
				summaryWindow: opts.window,
				timeline,
				lastOkAt: now(),
			}
		} catch (error) {
			if (gen !== generation) return
			failures++
			delay = Math.min(BACKOFF_MAX_MS, opts.interval * 1000 * 2 ** Math.min(failures, 4))
			snap = {
				status: undefined,
				lastOkAt: snap.lastOkAt,
				error: error instanceof Error ? error.message : String(error),
			}
		} finally {
			if (busyGen === gen) busyGen = -1
		}
		if (gen !== generation || stopped) return
		publish(snap)
		timer = setTimer(tick, delay)
	}

	return {
		start() {
			if (!stopped) return
			stopped = false
			generation++
			failures = 0
			summaryAt = 0
			snap = { connecting: true }
			publish(snap)
			void tick()
		},
		stop() {
			stopped = true
			generation++
			if (timer !== undefined) clearTimer(timer)
			timer = undefined
			controller?.abort()
		},
		/** Força um ciclo já (se não houver um em andamento). */
		refresh() {
			if (stopped || busyGen === generation) return
			if (timer !== undefined) clearTimer(timer)
			timer = undefined
			void tick()
		},
		get snapshot() {
			return snap
		},
	}
}
