// oc-context — the live prefill line (local addition, 2026-11-29): how far the orquestrator's loaded model has read
// the prompt it is reading now. Pure and testable outside opencode (node --test test/prefill.test.mjs); tui.tsx draws.
//
// Data: GET {orq}/status -> the loaded model and its port; while it has a request in flight,
// GET http://{orq host}:{port}/metrics -> `live` (maya's server: state "reading", prompt_read of prompt_total, the
// position reached - a prefix the conversation cache already held counts as read - and prompt_reused, that prefix).
// Read-only (GET), one poller for every mounted block, polls only while a session on the local provider is shown.

export const DEFAULTS = {
	url: "http://127.0.0.1:8080", // the orquestrator (OC_CONTEXT_ORQ_URL)
	provider: "local", // the opencode provider id that is the orquestrator (OC_CONTEXT_ORQ_PROVIDER)
	fastMs: 1000, // while a prompt is being read
	slowMs: 2000, // otherwise
	timeoutMs: 1200,
	backoffMaxMs: 15000, // the orquestrator down: 4, 8, 15 s
}

export function resolveOptions(env = {}) {
	let url = DEFAULTS.url
	const raw = typeof env.OC_CONTEXT_ORQ_URL === "string" ? env.OC_CONTEXT_ORQ_URL.trim() : ""
	if (raw) {
		try {
			const u = new URL(raw)
			if (u.protocol === "http:" || u.protocol === "https:")
				url = `${u.origin}${u.pathname.replace(/\/+$/, "").replace(/\/v1$/, "")}`
		} catch {}
	}
	const provider =
		typeof env.OC_CONTEXT_ORQ_PROVIDER === "string" && env.OC_CONTEXT_ORQ_PROVIDER.trim()
			? env.OC_CONTEXT_ORQ_PROVIDER.trim()
			: DEFAULTS.provider
	return { ...DEFAULTS, url, provider }
}

/** The loaded model, its port and whether it has a request in flight, from the orquestrator's /status. */
export function loadedModel(status) {
	const model = status?.current ?? status?.llm?.current
	if (typeof model !== "string" || !model) return undefined
	const port = Number(status?.models?.[model]?.port)
	if (!Number.isInteger(port) || port <= 0) return undefined
	const inflight = Number(status?.inflight?.[model] ?? 0) > 0
	return { model, port, inflight }
}

/** The model server's base URL: the orquestrator's host, the model's port. */
export function modelBase(orqUrl, port) {
	const u = new URL(orqUrl)
	return `${u.protocol}//${u.hostname}:${port}`
}

/** maya's `live` -> the prefill figure, or undefined when no prompt is being read. */
export function prefillView(live, model) {
	if (!live || live.state !== "reading") return undefined
	if (live.prompt_total == null || live.prompt_read == null) return undefined // (Number(null) is 0)
	const total = Number(live.prompt_total)
	const read = Number(live.prompt_read)
	if (!Number.isFinite(total) || total <= 0 || !Number.isFinite(read)) return undefined
	const at = Math.min(Math.max(read, 0), total)
	const reused = Math.min(Math.max(Number(live.prompt_reused) || 0, 0), total)
	const elapsed = Number(live.elapsed_s)
	const done = at - reused // read in this request
	let rate
	if (done > 0 && elapsed > 0) rate = done / elapsed
	else if (Number(live.prefill_tok_s_mean) > 0) rate = Number(live.prefill_tok_s_mean)
	const eta = rate > 0 ? (total - at) / rate : undefined
	return {
		model,
		read: at,
		total,
		reused,
		fromZero: reused === 0,
		fraction: at / total,
		percent: Math.floor((at / total) * 100), // (100 only once it is all read)
		rate,
		etaS: eta,
		elapsedS: elapsed > 0 ? elapsed : undefined,
	}
}

const EIGHTHS = ["", "▏", "▎", "▍", "▌", "▋", "▊", "▉"]

/** A bar of `width` cells, eighths at the edge. */
export function bar(fraction, width) {
	const f = Math.min(Math.max(Number(fraction) || 0, 0), 1)
	const eighths = Math.round(f * width * 8)
	const full = Math.floor(eighths / 8)
	const part = EIGHTHS[eighths % 8]
	const filled = "█".repeat(full) + part
	return { filled, empty: "░".repeat(Math.max(0, width - full - (part ? 1 : 0))) }
}

/** "1.2K", "83.8K", "1.0M" - the shape the Context block prints. */
export function compact(value) {
	const v = Math.round(Number(value) || 0)
	if (v < 1000) return String(v)
	if (v < 1_000_000) return `${(v / 1000).toFixed(1)}K`
	return `${(v / 1_000_000).toFixed(1)}M`
}

/** 35s, 1m40s, 1h02m */
export function duration(seconds) {
	const s = Math.max(0, Math.round(Number(seconds) || 0))
	if (s < 60) return `${s}s`
	if (s < 3600) return `${Math.floor(s / 60)}m${String(s % 60).padStart(2, "0")}s`
	return `${Math.floor(s / 3600)}h${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}m`
}

/** The strings tui.tsx paints. */
export function prefillLines(view, barWidth = 12) {
	if (!view) return undefined
	const b = bar(view.fraction, barWidth)
	return {
		barFilled: b.filled,
		barEmpty: b.empty,
		percent: `${view.percent}%`,
		counts: `${compact(view.read)}/${compact(view.total)}`,
		origin: view.fromZero ? "do zero" : `cache ${compact(view.reused)}`,
		fromZero: view.fromZero,
		speed:
			view.rate > 0
				? `${Math.round(view.rate)} t/s` + (view.etaS !== undefined ? ` · ~${duration(view.etaS)}` : "")
				: undefined,
		model: view.model,
	}
}

/**
 * One poller: start() / stop(); publish(view | undefined) after every cycle. One cycle at a time, a timeout a
 * request, backoff while the orquestrator does not answer.
 */
export function createPoller(deps) {
	const { opts, publish } = deps
	const fetchImpl = deps.fetchImpl ?? globalThis.fetch
	const setTimer = deps.setTimer ?? ((fn, ms) => setTimeout(fn, ms))
	const clearTimer = deps.clearTimer ?? ((t) => clearTimeout(t))

	let stopped = true
	let generation = 0
	let failures = 0
	let timer
	let controller

	const getJson = async (url, outer) => {
		const ctl = new AbortController()
		const t = setTimeout(() => ctl.abort(), opts.timeoutMs)
		const cancel = () => ctl.abort()
		outer.addEventListener("abort", cancel, { once: true })
		try {
			const response = await fetchImpl(url, { method: "GET", headers: { accept: "application/json" }, signal: ctl.signal })
			if (!response.ok) throw new Error(`HTTP ${response.status}`)
			return await response.json()
		} finally {
			clearTimeout(t)
			outer.removeEventListener("abort", cancel)
		}
	}

	async function tick(gen) {
		if (stopped || gen !== generation) return
		controller = new AbortController()
		const { signal } = controller
		let view
		let delay = opts.slowMs
		try {
			const loaded = loadedModel(await getJson(`${opts.url}/status`, signal))
			if (loaded?.inflight) {
				const metrics = await getJson(`${modelBase(opts.url, loaded.port)}/metrics`, signal)
				view = prefillView(metrics?.live, loaded.model)
				if (view) delay = opts.fastMs
			}
			failures = 0
		} catch {
			failures++
			view = undefined
			delay = Math.min(opts.backoffMaxMs, opts.slowMs * 2 ** Math.min(failures, 4))
		}
		if (stopped || gen !== generation) return
		publish(view)
		timer = setTimer(() => tick(gen), delay)
	}

	return {
		start() {
			if (!stopped) return
			stopped = false
			failures = 0
			void tick(++generation)
		},
		stop() {
			if (stopped) return
			stopped = true
			generation++
			if (timer !== undefined) clearTimer(timer)
			timer = undefined
			controller?.abort()
			publish(undefined)
		},
	}
}
