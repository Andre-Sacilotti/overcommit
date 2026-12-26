// oc-orq-stats: lado TUI. Bloco "Orquestrador" na sidebar da sessão: modelo carregado, cache hit rate
// (janela e último pedido) e tok/s (decode e prefill). Só leitura (GET): o bloco não executa ações.
// Dados e layout em ./core.js (puro, testável fora do opencode); aqui só ciclo de vida, tema e pintura.
import { Plugin } from "@opencode/plugin/tui"
import { createMemo, createSignal, For, onCleanup, Show } from "solid-js"
import { buildView, createPoller, renderView, resolveOptions } from "./core.js"

const FALLBACK: Record<string, string> = {
	base: "#d4d4d4",
	muted: "#8b949e",
	good: "#3fb950",
	warn: "#d29922",
	bad: "#f85149",
	info: "#58a6ff",
	track: "#484f58",
}

/** Primeiro token do tema que existir; senão a cor fixa. As cores são o tipo do renderizador (RGBA). */
function pick(theme: any, fallback: string, ...paths: string[][]): any {
	for (const path of paths) {
		let node: any = theme
		for (const key of path) node = node?.[key]
		if (node !== undefined && node !== null) return node
	}
	return fallback
}

/** Papel da cor -> token do tema atual (lido a cada pintura: acompanha tema claro/escuro). */
function roleColour(theme: any, role: string | undefined): any {
	switch (role) {
		case "muted":
			return pick(theme, FALLBACK.muted, ["text", "muted"])
		case "good":
			return pick(theme, FALLBACK.good, ["text", "feedback", "success", "base"])
		case "warn":
			return pick(theme, FALLBACK.warn, ["text", "feedback", "warning", "base"])
		case "bad":
			return pick(theme, FALLBACK.bad, ["text", "feedback", "error", "base"])
		case "info":
			return pick(theme, FALLBACK.info, ["text", "feedback", "info", "base"])
		case "track":
			return pick(theme, FALLBACK.track, ["border", "base"], ["text", "muted"])
		default:
			return pick(theme, FALLBACK.base, ["text", "base"])
	}
}

export default Plugin.define({
	id: "oc-orq-stats.tui",
	setup(context: any) {
		const opts = resolveOptions(context.options, process.env)
		const [snap, setSnap] = createSignal<any>({ connecting: true })
		const poller = createPoller({ opts, publish: setSnap })

		// um único poller para todos os blocos montados (várias sessões/abas): só polla enquanto houver um
		let refs = 0
		const acquire = () => {
			if (++refs === 1) poller.start()
			let released = false
			return () => {
				if (released) return
				released = true
				if (--refs === 0) poller.stop()
			}
		}

		// "aberto/recolhido" fica salvo pelo opencode; lido só no primeiro desenho, nunca no setup
		let viewStore: any
		const openState = () => (viewStore ??= context.storage.store("view", { initial: { open: true } }))

		const Block = () => {
			const [state, update] = openState()
			const [width, setWidth] = createSignal(36)
			onCleanup(acquire())

			const view = createMemo(() => {
				try {
					return buildView(snap(), opts)
				} catch (error) {
					return { kind: "bad" }
				}
			})
			const hidden = createMemo(() => {
				const kind = (view() as any).kind
				return opts.offline === "hide" && (kind === "offline" || kind === "connecting")
			})
			const rendered = createMemo(() => {
				try {
					return renderView(view(), width(), opts, { open: state.open })
				} catch (error) {
					return { title: [{ t: "Orquestrador", r: "base", b: true }], body: [[{ t: "erro ao desenhar", r: "bad" }]] }
				}
			})

			const toggle = () => {
				void update((draft: any) => {
					draft.open = !draft.open
				}).catch(() => {})
			}
			const paint = (segments: any[]) =>
				segments.map((s: any) => (
					<span style={{ fg: roleColour(context.theme, s.r), bold: s.b === true }}>{s.t}</span>
				))

			return (
				<Show when={!hidden()}>
					<box
						flexDirection="column"
						onSizeChange={function (this: any) {
							const measured = this.width
							if (measured > 0 && measured !== width()) queueMicrotask(() => setWidth(measured))
						}}
					>
						<text wrapMode="none" selectable={false} onMouseDown={toggle}>
							{paint(rendered().title)}
						</text>
						<For each={rendered().body}>
							{(line: any[]) => (
								<text wrapMode="none" selectable={false}>
									{paint(line)}
								</text>
							)}
						</For>
					</box>
				</Show>
			)
		}

		const dispose = context.ui.slot({ append: "sidebar.content", render: () => <Block /> })
		return () => {
			dispose()
			poller.stop()
		}
	},
})
