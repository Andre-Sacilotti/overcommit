import { appendFileSync, readFileSync, writeFileSync } from "node:fs"
import { createHash } from "node:crypto"

const OUT = "/tmp/opencode/prefix-probe.jsonl"
const HTTP_OUT = "/tmp/opencode/http-probe.jsonl"
// The wire pin is on by default; STRATA_PREFIX_PIN=0 disables it without removing the probe.
const PIN = process.env.STRATA_PREFIX_PIN !== "0"
const contextFile = (session: string) => `/tmp/opencode/prefix-probe-context-${session}.json`
const toolsFile = (session: string) => `/tmp/opencode/prefix-probe-tools-${session}.json`
const hash = (value: unknown) =>
  createHash("sha256").update(typeof value === "string" ? value : JSON.stringify(value)).digest("hex").slice(0, 16)

const systemText = (system: any[] = []) => system.map((part) => part?.text ?? "").join("\n")
const messageKey = (message: any) => ({ role: message?.role, content: message?.content })
const toolView = (tools: any = {}) =>
  Object.entries(tools)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([name, tool]: any) => ({ name, hash: hash({ description: tool?.description, input: tool?.input }) }))
const sourceView = (system: any[] = []) =>
  system
    .flatMap((part: any) => part?.metadata?.experimental?.instructions ?? [])
    .map((source: any) => ({ key: source.key, hash: hash(source.text) }))

const summary = (event: any) => ({
  at: new Date().toISOString(),
  session: event.sessionID,
  agent: event.agent,
  model: `${event.model?.providerID}/${event.model?.id}/${event.model?.variant ?? ""}`,
  systemHash: hash(systemText(event.system)),
  sources: sourceView(event.system),
  toolsHash: hash(toolView(event.tools)),
  tools: toolView(event.tools).map((tool) => tool.name),
  toolOrder: Object.keys(event.tools ?? {}),
  messagesHash: hash((event.messages ?? []).slice(0, 3).map(messageKey)),
  messageCount: event.messages?.length ?? 0,
  messages: (event.messages ?? []).slice(0, 3).map((message: any) => ({
    role: message?.role,
    hash: hash(messageKey(message)),
  })),
})

const last = new Map<string, any>()

export default {
  id: "prefix-probe",
  async setup(ctx: any) {
    await ctx.session.hook("context", (event: any) => {
      try {
        appendFileSync(OUT, JSON.stringify({ ...summary(event), kind: "context" }) + "\n")
        const record = {
          model: summary(event).model,
          system: structuredClone(event.system),
          tools: structuredClone(event.tools),
          first: (event.messages ?? []).slice(0, 3).map(messageKey),
        }
        last.set(event.sessionID, record)
        // Persisted so a compaction still finds the last primary after a plugin reload.
        writeFileSync(contextFile(event.sessionID), JSON.stringify(record))
        // The full definitions, in the order the request layer will serialize them (the sorted hash hides order).
        writeFileSync(toolsFile(event.sessionID), JSON.stringify({ at: record.model, tools: event.tools }))
      } catch {}
    })

    // The real wire request, after every hook and the provider's serialization: the only place where tool
    // order, system rendering and chat-template kwargs can be compared byte for byte.
    await ctx.session.hook("http.request", async (event: any) => {
      try {
        if (event?.kind !== "primary" && event?.kind !== "compaction") return
        if (!String(event?.model?.providerID ?? "").includes("local")) return
        const text = await event.request.clone().text()
        let body: any
        try {
          body = JSON.parse(text)
        } catch {
          appendFileSync(HTTP_OUT, JSON.stringify({ at: new Date().toISOString(), kind: "http-unparsed", session: event.sessionID, requestKind: event.kind, contentType: event.request.headers.get("content-type"), bytes: text.length }) + "\n")
          return
        }
        const messages = Array.isArray(body?.messages) ? body.messages : []
        const tools = Array.isArray(body?.tools) ? body.tools : []
        const system = body?.system ?? messages.filter((m: any) => m?.role === "system")
        const view = {
          at: new Date().toISOString(),
          kind: "http",
          requestKind: event.kind,
          session: event.sessionID,
          agent: event.agent,
          model: `${event.model?.providerID}/${event.model?.id}/${event.model?.variant ?? ""}`,
          keys: Object.keys(body ?? {}),
          toolsHash: hash(JSON.stringify(tools)),
          toolsOrder: tools.map((t: any) => t?.function?.name ?? t?.name ?? "?"),
          toolCount: tools.length,
          systemHash: hash(typeof system === "string" ? system : JSON.stringify(system)),
          messageCount: messages.length,
          messagesHash: hash(JSON.stringify(messages)),
          firstMessages: messages.slice(0, 4).map((m: any) => ({ role: m?.role, hash: hash(JSON.stringify(m?.content)) })),
          maxTokens: body?.max_tokens ?? body?.max_completion_tokens,
          temperature: body?.temperature,
          topP: body?.top_p,
          reasoningEffort: body?.reasoning_effort ?? body?.reasoning?.effort,
          chatTemplateKwargs: body?.chat_template_kwargs,
          toolChoice: body?.tool_choice,
          stream: body?.stream,
        }
        appendFileSync(HTTP_OUT, JSON.stringify(view) + "\n")

        if (event.kind === "primary") {
          writeFileSync(`/tmp/opencode/http-primary-${event.sessionID}.json`, JSON.stringify({ at: view.at, model: view.model, body }, null, 2))
          return
        }

        writeFileSync(`/tmp/opencode/http-compaction-${Date.now()}.json`, JSON.stringify({ at: view.at, model: view.model, body }, null, 2))
        let prev: any
        try {
          prev = JSON.parse(readFileSync(`/tmp/opencode/http-primary-${event.sessionID}.json`, "utf8"))
        } catch {}
        if (!prev?.body) return
        const before = Array.isArray(prev.body.messages) ? prev.body.messages : []
        const beforeTools = Array.isArray(prev.body.tools) ? prev.body.tools : []
        const beforeSystem = prev.body.system ?? before.filter((m: any) => m?.role === "system")
        const count = Math.min(before.length, messages.length)
        let firstDifferentMessage = -1
        for (let i = 0; i < count; i++) {
          if (JSON.stringify(before[i]) !== JSON.stringify(messages[i])) {
            firstDifferentMessage = i
            break
          }
        }
        appendFileSync(
          HTTP_OUT,
          JSON.stringify({
            at: view.at,
            kind: "http-compare",
            session: event.sessionID,
            sameTools: hash(JSON.stringify(beforeTools)) === view.toolsHash,
            sameToolOrder: JSON.stringify(beforeTools.map((t: any) => t?.function?.name ?? t?.name)) === JSON.stringify(view.toolsOrder),
            sameSystem: hash(typeof beforeSystem === "string" ? beforeSystem : JSON.stringify(beforeSystem)) === view.systemHash,
            sameMessagePrefix: firstDifferentMessage === -1,
            firstDifferentMessage,
            primaryMessages: before.length,
            compactionMessages: messages.length,
            primaryToolsOrder: beforeTools.map((t: any) => t?.function?.name ?? t?.name),
            compactionToolsOrder: view.toolsOrder,
            primaryGeneration: {
              maxTokens: prev.body.max_tokens ?? prev.body.max_completion_tokens,
              temperature: prev.body.temperature,
              topP: prev.body.top_p,
              reasoningEffort: prev.body.reasoning_effort ?? prev.body.reasoning?.effort,
              chatTemplateKwargs: prev.body.chat_template_kwargs,
              toolChoice: prev.body.tool_choice,
            },
            compactionGeneration: {
              maxTokens: view.maxTokens,
              temperature: view.temperature,
              topP: view.topP,
              reasoningEffort: view.reasoningEffort,
              chatTemplateKwargs: view.chatTemplateKwargs,
              toolChoice: view.toolChoice,
            },
          }) + "\n",
        )

        // Pin the wire prefix.  The compaction path moves a late agent/instruction update into the first
        // system message, changing the prompt right after the tools even though every message after it is
        // the same.  Restoring the last primary's first system makes this request the primary's prefix + the
        // new tail, so the conversation cache can reuse it.  Only when the rest of the primary's messages
        // still line up; otherwise this would make the request wrong, not just slower.
        const primary = before
        if (PIN && primary.length > 0 && messages.length > 0 && primary[0]?.role === "system" &&
            messages[0]?.role === "system" && JSON.stringify(primary[0]) !== JSON.stringify(messages[0])) {
          let aligned = true
          for (let i = 1; i < primary.length && i < messages.length; i++) {
            if (JSON.stringify(primary[i]) !== JSON.stringify(messages[i])) {
              aligned = false
              break
            }
          }
          const pin = {
            at: view.at,
            kind: "http-pin",
            session: event.sessionID,
            firstSystemBefore: hash(JSON.stringify(messages[0])),
            firstSystemAfter: hash(JSON.stringify(primary[0])),
            primaryMessages: primary.length,
            compactionMessages: messages.length,
            pinned: aligned,
          }
          if (aligned) {
            messages[0] = structuredClone(primary[0])
            const headers = new Headers(event.request.headers)
            headers.delete("content-length")
            headers.set("content-type", "application/json")
            event.request = new Request(event.request.url, {
              method: event.request.method,
              headers,
              body: JSON.stringify(body),
            })
            writeFileSync(`/tmp/opencode/http-compaction-pinned-${Date.now()}.json`,
              JSON.stringify({ at: view.at, session: event.sessionID, body }, null, 2))
          } else {
            ;(pin as any).reason = "the messages after the first system differ"
          }
          appendFileSync(HTTP_OUT, JSON.stringify(pin) + "\n")
        }
      } catch {}
    })

    await ctx.session.hook("compaction", (event: any) => {
      try {
        const current = summary(event)
        appendFileSync(OUT, JSON.stringify({ ...current, kind: "compaction" }) + "\n")

        // Always keep the compaction's full system, even when no primary was captured.
        writeFileSync(
          `/tmp/opencode/prefix-probe-compaction-${Date.now()}.json`,
          JSON.stringify(
            {
              at: current.at,
              session: event.sessionID,
              model: current.model,
              sources: current.sources,
              system: event.system,
              firstMessages: (event.messages ?? []).slice(0, 3),
            },
            null,
            2,
          ),
        )

        let kept = last.get(event.sessionID)
        if (!kept) {
          try {
            kept = JSON.parse(readFileSync(contextFile(event.sessionID), "utf8"))
          } catch {}
        }
        if (!kept) return

        const context = {
          systemHash: hash(systemText(kept.system)),
          toolsHash: hash(toolView(kept.tools)),
          messagesHash: hash(kept.first),
        }
        const file = `/tmp/opencode/prefix-probe-${Date.now()}.json`
        writeFileSync(
          file,
          JSON.stringify(
            {
              at: current.at,
              session: event.sessionID,
              sameSystem: current.systemHash === context.systemHash,
              sameTools: current.toolsHash === context.toolsHash,
              sameFirstMessages: current.messagesHash === context.messagesHash,
              compaction: { model: current.model, system: event.system },
              lastContext: { model: kept.model, system: kept.system },
            },
            null,
            2,
          ),
        )
        appendFileSync(
          OUT,
          JSON.stringify({
            at: current.at,
            kind: "compare",
            session: event.sessionID,
            sameSystem: current.systemHash === context.systemHash,
            sameTools: current.toolsHash === context.toolsHash,
            sameFirstMessages: current.messagesHash === context.messagesHash,
            file,
          }) + "\n",
        )
      } catch {}
    })
  },
}
