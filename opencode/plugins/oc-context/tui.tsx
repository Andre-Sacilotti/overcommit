// oc-context — TUI half: the sidebar's context block, its figure and its colours. Record: docs/oc-context.md.
// Local addition (2026-11-29): a live "Prefill" line under it while the orquestrator's model reads a prompt
// (./prefill.js: the poller and the figures).
import { Plugin } from "@opencode/plugin/tui"
import { createEffect, createMemo, createSignal, onCleanup, Show } from "solid-js"
import { createPoller, prefillLines, resolveOptions } from "./prefill.js"

const PREFILL_BAR_CELLS = 12

const CONTEXT_YELLOW_PERCENT = 60
const CONTEXT_RED_PERCENT = 80

const CONTEXT_GLYPH = "\u{f0199}"

const FALLBACK_GREEN = "#3fb950"
const FALLBACK_YELLOW = "#d29922"
const FALLBACK_RED = "#f85149"
const FALLBACK_ACCENT = "#79c0ff"
const FALLBACK_DIM = "#8b949e"

const USD = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" })

/** Compact token count, the shape the TUI itself prints ("1.0M"). */
function compactTokens(value: number): string {
	if (value < 1000) return String(value)
	if (value < 1_000_000) return `${(value / 1000).toFixed(1)}K`
	return `${(value / 1_000_000).toFixed(1)}M`
}

function contextUsage(
	messages: any[] | undefined,
	revertMessageID: string | undefined,
): { used: number; ref?: any } | undefined {
	if (!messages || messages.length === 0) return undefined
	const revert = revertMessageID ? messages.findIndex((message) => message?.id === revertMessageID) : -1
	if (revertMessageID && revert === -1) return undefined
	const stop = revert === -1 ? messages.length : revert
	let compaction = -1
	for (let i = stop - 1; i >= 0; i--) {
		if (messages[i]?.type === "compaction" && messages[i]?.status === "completed") {
			compaction = i
			break
		}
	}
	let picked: any
	for (let i = stop - 1; i > compaction; i--) {
		if (messages[i]?.type === "assistant" && messages[i]?.tokens !== undefined) {
			picked = messages[i]
			break
		}
	}
	if (!picked) return undefined
	const tokens = picked.tokens
	const used = tokens.input + tokens.output + tokens.reasoning + tokens.cache.read + tokens.cache.write
	if (used <= 0) return undefined
	return { used, ref: picked.model }
}

export default Plugin.define({
	id: "oc-context.tui",
	setup(context: any) {
		/** First candidate path the theme defines; colours are the renderer's own type. */
		const themeColour = (...paths: string[][]): any => {
			for (const path of paths) {
				let node: any = context.theme
				for (const key of path) node = node?.[key]
				if (node !== undefined && node !== null) return node
			}
			return undefined
		}
		const BASE = themeColour(["text", "base"])
		const DIM = themeColour(["text", "muted"], ["text", "faint"]) ?? FALLBACK_DIM
		const YELLOW =
			themeColour(["text", "feedback", "warning", "base"], ["syntax", "type"], ["syntax", "number"]) ??
			FALLBACK_YELLOW
		const RED =
			themeColour(["diff", "text", "removed"], ["syntax", "keyword"], ["text", "feedback", "error", "base"]) ??
			FALLBACK_RED
		const GREEN =
			themeColour(["syntax", "string"], ["diff", "text", "added"], ["text", "feedback", "success", "base"]) ??
			FALLBACK_GREEN
		const ACCENT =
			themeColour(["syntax", "function"], ["syntax", "variable"], ["text", "base"]) ?? FALLBACK_ACCENT
		const TRACK = themeColour(["border", "base"], ["text", "muted"]) ?? FALLBACK_DIM

		// the prefill line: one poller for every mounted block, running only while one shows a local-provider session
		const prefillOpts = resolveOptions(process.env)
		const [prefill, setPrefill] = createSignal<any>(undefined)
		const poller = createPoller({ opts: prefillOpts, publish: setPrefill })
		let pollers = 0
		const acquirePoller = () => {
			if (++pollers === 1) poller.start()
			let released = false
			return () => {
				if (released) return
				released = true
				if (--pollers === 0) poller.stop()
			}
		}

		const Block = (props: any) => {
			/** The session's model is the orquestrator's (its provider): the prefill line may show. */
			const local = createMemo(() => {
				const sessionID = props.sessionID
				if (!sessionID) return false
				const session = context.data.session.get(sessionID)
				if (!session) return false
				const ref =
					session.model ??
					contextUsage(context.data.session.message.list(sessionID), session.revert?.messageID)?.ref
				return ref?.providerID === prefillOpts.provider
			})
			createEffect(() => {
				if (local()) onCleanup(acquirePoller())
			})
			const reading = createMemo(() =>
				local() ? prefillLines(prefill(), PREFILL_BAR_CELLS) : undefined,
			)

			/** Everything the block needs, **pre-formatted in the memo** — a value read in the callback
			 *  body of a `Show` is read once and never again. */
			const figure = createMemo(() => {
				const sessionID = props.sessionID
				if (!sessionID) return undefined
				const session = context.data.session.get(sessionID)
				if (!session) return undefined
				const models = context.data.location.model.list(session.location)
				const usage = contextUsage(context.data.session.message.list(sessionID), session.revert?.messageID)
				const cost = context.data.session.cost(sessionID)
				const spent = typeof cost === "number" && cost > 0 ? USD.format(cost) : undefined
				if (!usage && !spent) return undefined
				const ref = usage?.ref ?? session.model
				const model = models?.find(
					(candidate: any) => candidate.providerID === ref?.providerID && candidate.id === ref?.id,
				)
				const limit = model?.limit?.context
				const positive = typeof limit === "number" && limit > 0
				const used = usage?.used ?? 0
				const percent = usage && positive ? (used / limit) * 100 : undefined
				return {
					tokens: used.toLocaleString(),
					percent: percent === undefined ? undefined : Math.round(percent),
					window: positive ? compactTokens(limit) : undefined,
					spent,
					colour:
						percent === undefined
							? GREEN
							: percent >= CONTEXT_RED_PERCENT
								? RED
								: percent >= CONTEXT_YELLOW_PERCENT
									? YELLOW
									: GREEN,
				}
			})

			return (
				<box>
				<Show when={figure()}>
					{(value: any) => (
						<box>
							<text fg={BASE}>
								<span style={{ fg: DIM }}>{CONTEXT_GLYPH} </span>
								<b>Context</b>
							</text>
							<text>
								<span style={{ fg: value().colour }}>{value().tokens}</span>
								<span style={{ fg: DIM }}> tokens</span>
							</text>
							<Show when={value().percent !== undefined}>
								<text>
									<span style={{ fg: value().colour }}>{value().percent}</span>
									<span style={{ fg: DIM }}>% used</span>
									<Show when={value().window}>
										<span style={{ fg: DIM }}> of </span>
										<span style={{ fg: ACCENT }}>{value().window}</span>
									</Show>
								</text>
							</Show>
							<Show when={value().spent}>
								<text fg={DIM}>{value().spent} spent</text>
							</Show>
						</box>
					)}
				</Show>
				<Show when={reading()}>
					{(p: any) => (
						<box>
							<text>
								<span style={{ fg: DIM }}>Prefill </span>
								<span style={{ fg: ACCENT }}>{p().barFilled}</span>
								<span style={{ fg: TRACK }}>{p().barEmpty}</span>
								<span style={{ fg: BASE }}> {p().percent}</span>
							</text>
							<text>
								<span style={{ fg: ACCENT }}>{p().counts}</span>
								<span style={{ fg: DIM }}> · </span>
								<span style={{ fg: p().fromZero ? YELLOW : GREEN }}>{p().origin}</span>
							</text>
							<Show when={p().speed}>
								<text fg={DIM}>{p().speed}</text>
							</Show>
						</box>
					)}
				</Show>
				</box>
			)
		}

		context.ui.slot({ prepend: "sidebar.content", render: (props: any) => <Block {...props} /> })
	},
})
