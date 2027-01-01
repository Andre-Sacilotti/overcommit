import { appendFileSync } from "node:fs"

// Estende a janela de retry do OpenCode para sobreviver a quedas curtas do tunel/VPN.
// Sem editar opencode.json: arquivos .ts/.js em ~/.config/opencode/plugins/ sao descobertos sozinhos.
const LOG = process.env.OPENCODE_RETRY_LOG ?? "/tmp/opencode/retry-extend.jsonl"
const PROVIDERS = (process.env.OPENCODE_RETRY_PROVIDERS ?? "maya")
  .split(",")
  .map((value) => value.trim())
  .filter(Boolean)
const EARLY_MS = envNumber("OPENCODE_RETRY_EARLY_MS", 20_000)
const LATE_MS = envNumber("OPENCODE_RETRY_LATE_MS", 60_000)
const LATE_FROM = envNumber("OPENCODE_RETRY_LATE_FROM", 4)
const MAX_MS = envNumber("OPENCODE_RETRY_MAX_MS", 300_000)

function envNumber(name: string, fallback: number) {
  const value = Number(process.env[name])
  return Number.isFinite(value) && value >= 0 ? value : fallback
}

export default {
  id: "retry-extend",
  async setup(ctx: any) {
    await ctx.session.hook("retry", (event: any) => {
      try {
        const provider = event.model?.providerID
        if (PROVIDERS.length > 0 && !PROVIDERS.includes(provider)) return
        if (!event.decision?.retry) return
        const step = event.attempt >= LATE_FROM ? LATE_MS : EARLY_MS
        const desired = Math.min(MAX_MS, step)
        const current = Number(event.decision.delay)
        const delay = Math.max(Number.isFinite(current) ? current : 0, desired)
        event.decision = { retry: true, delay }
        appendFileSync(
          LOG,
          JSON.stringify({
            at: new Date().toISOString(),
            sessionID: event.sessionID,
            agent: event.agent,
            provider,
            model: event.model?.id,
            attempt: event.attempt,
            delay,
            error: event.error?.type ?? event.error?.name,
            message: event.error?.message,
          }) + "\n",
        )
      } catch {}
    })
  },
}
