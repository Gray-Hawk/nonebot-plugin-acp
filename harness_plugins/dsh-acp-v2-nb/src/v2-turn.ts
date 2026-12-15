/** ACP v2 prompt insertion and foreground execution for one DSH Agent. */
import type { Context } from '@deepseek-ai/cordis'
import { createHash, randomUUID } from 'node:crypto'
import type { AssistantStreamFrame } from '@deepseek-ai/dsh-agent'
import { brandString } from '@deepseek-ai/dsh-brand'
import { parseCommand, type CommandSubmitAttachment } from '@deepseek-ai/dsh-commands'
import type {} from '@deepseek-ai/dsh-compaction'
import { freezeMessage, type MessageId } from '@deepseek-ai/dsh-llm'
import type { SessionEvent } from '@deepseek-ai/dsh-session'
import { ContentBlock, RequestError, type AvailableCommand, type PromptRequest, type PromptResponse, type SessionUpdate, type IdleStateUpdate } from '@agentclientprotocol/sdk/experimental/v2'
import { turnContext } from './context.ts'
import { AcpContentError, admitAcpPrompt, assistantBlockToAcp, imageMediaType } from './content.ts'
import type { AcpSession } from './session.ts'
import type { mountPreparedAcpMcpServers } from './mcp.ts'

type Pending = {
  request: PromptRequest
  id: MessageId
  signal: AbortSignal
  receipt: PromiseWithResolvers<PromptResponse>
  inserted: boolean
  context: string
}

/** Per-session ordering for foreground work, committed receipts, and output. */
export class AcpV2Turn {
  private readonly queue: Pending[] = []
  private readonly inserted = new Set<MessageId>()
  private readonly liveMessageIds = new Map<MessageId, string>()
  private pending: Pending | undefined
  private cancellation: AbortController | undefined
  private readonly lifetime = new AbortController()
  private closing: Promise<void> | undefined
  private mcpSetup: Promise<void> | undefined
  private stop: IdleStateUpdate | undefined
  private active = false
  private waiters = 0
  private output = Promise.resolve()
  private live: { id: string; text: boolean; thought: boolean } | undefined
  private worker: Promise<void> | undefined
  private mcp: Awaited<ReturnType<typeof mountPreparedAcpMcpServers>> | undefined
  private updatedAt: number
  private advertised = new Set<string>()

  /** @param ctx - context with the model and attachment services.
   * @param record - the DSH session and Agent this protocol projection owns.
   * @param notify - ordered writer for this session's updates.
   * @param imageEnabled - connection's negotiated admission for inline image prompts.
   * @param instructions - live text read by the session's scoped system-prompt section.
   */
  constructor(private readonly ctx: Context, readonly record: AcpSession, private readonly notify: (update: SessionUpdate) => Promise<void>, private readonly imageEnabled: boolean, readonly instructions: { text: string; turnContext: string }) {
    this.updatedAt = record.agent.session.header.createdAt
  }

  /** Restore insertion identities from DSH's committed log. @param events - retained history. */
  restore(events: readonly SessionEvent[]): void {
    for (const event of events) {
      this.observeActivity(event)
      if (event.type === 'user/message' && event.data.source.kind === 'user') this.inserted.add(event.data.id)
    }
  }

  /** Project and remember which registered local commands the Client can invoke. */
  commands(): AvailableCommand[] {
    const commands = this.record.agent.ctx.get('commands')?.list(this.record.agent) ?? []
    this.advertised = new Set(commands.map(command => command.name))
    return commands.map(command => ({ type: 'command', name: command.name, description: command.description,
      ...command.input === undefined ? {} : { input: { type: 'text', hint: command.input.hint } } }))
  }

  /** Replace, rather than patch, the whole effective command list. */
  commandsChanged(): void {
    if (!this.closing) this.emit({ sessionUpdate: 'available_commands_update', availableCommands: this.commands() })
  }

  /** Hold a submission until its message is inserted, not until the work finishes.
   * @param request - the standard prompt request.
   * @param signal - JSON-RPC cancellation (before insertion only).
   * @returns the inserted message identity, or an error if never inserted.
   */
  submit(request: PromptRequest, signal: AbortSignal): Promise<PromptResponse> {
    if (this.closing) return Promise.reject(RequestError.sessionNotFound(request.sessionId))
    const context = turnContext(request._meta)
    const key = request.idempotencyKey
    const id = brandString<MessageId>(key == null
      ? randomUUID()
      : `acp-v2-${createHash('sha256').update(JSON.stringify([request.sessionId, key])).digest('hex')}`)
    if (this.inserted.has(id)) return Promise.resolve({ messageId: id })
    const same = this.pending?.id === id ? this.pending : this.queue.find(item => item.id === id)
    if (same !== undefined) return same.receipt.promise
    const item: Pending = { request, id, signal, receipt: Promise.withResolvers(), inserted: false, context }
    this.queue.push(item)
    if (this.worker === undefined) {
      this.worker = this.runQueue().finally(() => { this.worker = undefined })
    }
    return item.receipt.promise
  }

  /** Cancel only the session's current foreground work and already-held prompts. */
  cancel(): void {
    for (const item of this.queue.splice(0)) item.receipt.reject(RequestError.requestCancelled())
    if (this.cancellation === undefined) return
    this.cancellation.abort()
    this.record.agent.cancel({ kind: 'user' })
  }

  /** Drain end-of-work updates before the close response. */
  shutdown(): Promise<void> {
    return this.closing ??= (async () => {
      this.lifetime.abort()
      this.cancel()
      try {
        await this.worker
        await this.output
      } finally {
        await this.mcpSetup?.catch(() => {})
        await this.mcp?.dispose()
      }
    })()
  }

  /** Replace the session's client-provided MCP servers only. @param mount - validated replacements. */
  async replaceMcp(mount: (signal: AbortSignal) => ReturnType<typeof mountPreparedAcpMcpServers>): Promise<void> {
    this.lifetime.signal.throwIfAborted()
    const setup = this.mcpSetup = (async () => {
      await this.mcp?.dispose()
      this.mcp = undefined
      const mounted = await mount(this.lifetime.signal)
      this.mcp = mounted
      this.lifetime.signal.throwIfAborted()
      if (mounted.unavailable > 0) this.emit({ sessionUpdate: 'notice', severity: 'warning', title: 'Some MCP servers are unavailable' })
    })()
    try { await setup } finally { this.mcpSetup = undefined }
  }

  /** Resynchronize aggregate foreground state without replaying messages. @returns the current snapshot. */
  state(): SessionUpdate {
    if (this.active) return this.waiters > 0
      ? { sessionUpdate: 'state_update', state: 'requires_action' }
      : { sessionUpdate: 'state_update', state: 'running' }
    return { sessionUpdate: 'state_update', state: 'idle', ...this.stop }
  }

  /** Wait for a standard reverse request within this foreground operation.
   * @param extra - optional tool/approval cancellation.
   * @param request - reverse request callback bound to this connection.
   * @returns the client's decision, if it wasn't cancelled.
   */
  async ask<T>(extra: AbortSignal | undefined, request: (signal: AbortSignal) => Promise<T>): Promise<T> {
    const local = this.cancellation?.signal
    const signals = [local, extra].filter(signal => signal !== undefined)
    const signal = AbortSignal.any(signals)
    signal.throwIfAborted()
    if (++this.waiters === 1 && this.active) this.emit(this.state())
    await this.output
    try {
      signal.throwIfAborted()
      return await request(signal)
    } finally {
      if (--this.waiters === 0 && this.active && !signal.aborted) this.emit(this.state())
    }
  }

  /** Serialize history and the state snapshot before later live updates.
   * @param read - retained committed events, or absent when no replay was requested.
   */
  synchronize(read?: () => Promise<readonly SessionEvent[]>, attach?: () => Promise<void>): Promise<void> {
    const snapshot = this.state()
    const info: SessionUpdate = { sessionUpdate: 'session_info_update', updatedAt: new Date(this.updatedAt).toISOString() }
    const op = this.output.then(async () => {
      if (read !== undefined) {
        for (const event of await read()) {
          if (event.type === 'user/message' && event.data.source.kind === 'user') {
            const content = await protocolContent(this.ctx, event.data.content)
            await this.notify({ sessionUpdate: 'user_message', messageId: event.data.id, content })
          } else if (event.type === 'assistant/message') {
            const id = this.liveMessageIds.get(event.data.message.id) ?? event.data.message.id
            for (const update of await assistantMessage(this.ctx, event, id)) await this.notify(update)
          } else {
            const update = await activityUpdate(this.ctx, event)
            if (update !== undefined) await this.notify(update)
          }
        }
        await this.notify({ sessionUpdate: 'replay_complete' })
      }
      await attach?.()
      await this.notify(info)
      await this.notify(snapshot)
    })
    this.output = op.catch(() => { this.ctx.logger.warn('ACP v2 resume synchronization failed') })
    return op
  }

  /** Process newly committed input and output. @param event - DSH committed event. */
  event(event: SessionEvent): void {
    this.observeActivity(event)
    const item = this.pending
    if (event.type === 'user/message' && item !== undefined && event.data.id === item.id) {
      this.insert(item)
    } else if (event.type === 'assistant/message') {
      const id = this.live?.id ?? event.data.message.id
      if (this.live !== undefined) this.liveMessageIds.set(event.data.message.id, id)
      this.enqueue(async () => {
        const updates = await assistantMessage(this.ctx, event, id)
        for (const update of updates) await this.notify(update)
      })
    } else if (event.type === 'turn/end') {
      switch (event.data.reason.kind) {
        case 'completed': this.stop = { stopReason: 'end_turn' }; break
        case 'max-tokens': this.stop = { stopReason: 'max_tokens' }; break
        case 'aborted': case 'interrupted':
          this.stop = this.cancellation?.signal.aborted === true ? { stopReason: 'cancelled' } : { stopReason: 'error' }
          break
        default: this.stop = { stopReason: 'error' }
      }
    } else if (event.type === 'tool/call' || event.type === 'tool/result' || event.type === 'compaction/start' || event.type === 'compaction/summary' || event.type === 'compaction/end') {
      const cancelled = this.cancellation?.signal.aborted === true
      this.enqueue(async () => {
        const update = await activityUpdate(this.ctx, event, cancelled)
        if (update !== undefined) await this.notify(update)
      })
    }
  }

  private insert(item: Pending): void {
    this.inserted.add(item.id)
    item.inserted = true
    this.emit({ sessionUpdate: 'user_message', messageId: item.id, content: item.request.prompt })
    item.receipt.resolve({ messageId: item.id })
  }

  private async localCommand(item: Pending, blocks: readonly ContentBlock[], signal: AbortSignal): Promise<boolean> {
    const registry = this.record.agent.ctx.get('commands')
    const firstText = blocks.find(ContentBlock.isText)
    if (registry === undefined || firstText === undefined) return false
    const parsed = parseCommand(firstText.text)
    if (parsed === undefined || !this.advertised.has(parsed.name) || registry.find(this.record.agent, parsed.name) === undefined) return false
    const attachments: CommandSubmitAttachment[] = []
    for (const block of blocks) {
      if (ContentBlock.isImage(block)) {
        const mediaType = imageMediaType(block.mimeType)
        if (mediaType === undefined) throw RequestError.invalidParams(undefined, 'unsupported command image type')
        attachments.push({ type: 'image', data: block.data, mediaType })
      } else if (block !== firstText) throw RequestError.invalidParams(undefined, 'unsupported additional command content')
    }
    this.stop = undefined
    this.running()
    this.insert(item)
    // DSH logs the command lifecycle, not an LLM message; the ACP echo is live-only.
    const result = await registry.execute(this.record.agent, firstText.text, attachments, signal)
    if (result?.result.text) this.emit({ sessionUpdate: 'agent_message', messageId: randomUUID(), content: [{ type: 'text', text: result.result.text }] })
    this.stop = result?.result.kind === 'success' ? { stopReason: 'end_turn' } : { stopReason: 'error' }
    return true
  }

  private observeActivity(event: SessionEvent): void {
    if (event.type === 'user/message' || event.type === 'assistant/message' || event.type === 'turn/end') {
      this.updatedAt = Math.max(this.updatedAt, event.time)
    }
  }

  /** Project DSH's actual provider delta, not a split terminal reply. @param frame - live DSH publication. */
  frame(frame: AssistantStreamFrame): void {
    if (frame.type === 'start') {
      this.live = { id: randomUUID(), text: false, thought: false }
      return
    }
    const live = this.live
    if (live === undefined) return
    if (frame.type === 'chunk') {
      if (frame.chunk.type === 'text-delta') {
        live.text = true
        this.emit({ sessionUpdate: 'agent_message_chunk', messageId: live.id, content: { type: 'text', text: frame.chunk.text } })
      } else if (frame.chunk.type === 'reasoning-delta') {
        live.thought = true
        this.emit({ sessionUpdate: 'agent_thought_chunk', messageId: live.id, content: { type: 'text', text: frame.chunk.text } })
      }
    } else {
      if (frame.outcome.kind !== 'committed' || frame.outcome.eventType !== 'assistant/message') {
        if (live.text) this.emit({ sessionUpdate: 'agent_message', messageId: live.id, content: [] })
        if (live.thought) this.emit({ sessionUpdate: 'agent_thought', messageId: live.id, content: [] })
      }
      this.live = undefined
    }
  }

  private emit(update: SessionUpdate): void {
    this.enqueue(() => this.notify(update))
  }

  private enqueue(operation: () => Promise<void>): void {
    this.output = this.output.then(operation).catch(() => { this.ctx.logger.warn('ACP v2 session/update failed') })
  }

  private async runQueue(): Promise<void> {
    for (let item = this.queue.shift(); item !== undefined; item = this.queue.shift()) {
      this.pending = item
      const cancellation = new AbortController()
      this.cancellation = cancellation
      // This endpoint supports session cancellation. Individual request aborts
      // are honored only before the Agent has accepted the message to its inbox.
      const signal = AbortSignal.any([cancellation.signal, item.signal])
      try {
        if (signal.aborted) throw RequestError.requestCancelled()
        const blocks = item.request.prompt
        if (await this.localCommand(item, blocks, signal)) continue
        const message = freezeMessage({
          id: item.id, role: 'user', source: { kind: 'user' },
          content: await admitAcpPrompt(this.ctx, this.record.agent.model.current(), blocks, this.imageEnabled, signal),
        })
        if (signal.aborted) throw RequestError.requestCancelled()
        this.stop = undefined
        this.instructions.turnContext = item.context
        this.record.agent.followup(message)
        if (this.record.agent.status === 'running') this.running()
        await this.record.agent.whenIdle()
        if (!item.inserted) throw cancellation.signal.aborted ? RequestError.requestCancelled() : RequestError.internalError(undefined, 'prompt was not inserted')
      } catch (error: unknown) {
        if (!item.inserted) item.receipt.reject(signal.aborted ? RequestError.requestCancelled() : error instanceof RequestError ? error
          : error instanceof AcpContentError && error.kind === 'invalid' ? RequestError.invalidParams(undefined, error.message) : RequestError.internalError())
        if (this.active && !cancellation.signal.aborted) this.stop = { stopReason: 'error' }
      } finally {
        this.instructions.turnContext = ''
        if (this.active) {
          this.active = false
          if (cancellation.signal.aborted) this.stop = { stopReason: 'cancelled' }
          this.emit(this.state())
          await this.output
        }
        this.cancellation = undefined
        this.pending = undefined
      }
    }
  }

  /** Announce real foreground work once per driver interval. */
  running(): void {
    if (this.active) return
    this.active = true
    this.emit(this.state())
  }
}

/** Project a committed message (or replayed message) as a whole-message replacement.
 * @param ctx - context with the attachment store.
 * @param event - retained assistant message.
 * @param id - actual entity ID in the connection's transcript.
 * @returns the text/image and thought updates.
 */
export async function assistantMessage(ctx: Context, event: SessionEvent<'assistant/message'>, id: string): Promise<SessionUpdate[]> {
  const content = await protocolContent(ctx, event.data.message.content)
  const thoughts = event.data.message.content.flatMap(block => block.type === 'reasoning' && block.text.length > 0
    ? [{ type: 'text' as const, text: block.text }] : [])
  return [
    ...content.length === 0 ? [] : [{ sessionUpdate: 'agent_message' as const, messageId: id, content }],
    ...thoughts.length === 0 ? [] : [{ sessionUpdate: 'agent_thought' as const, messageId: id, content: thoughts }],
  ]
}

async function protocolContent(ctx: Context, blocks: readonly Parameters<typeof assistantBlockToAcp>[1][]): Promise<ContentBlock[]> {
  const content = await Promise.all(blocks.map(block => assistantBlockToAcp(ctx, block)))
  return content.filter(block => block !== undefined)
}

function parseToolRawInput(raw: unknown): Record<string, unknown> | undefined {
  if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
    return raw as Record<string, unknown>
  }
  if (typeof raw !== 'string' || !raw.trim()) return undefined
  try {
    const parsed: unknown = JSON.parse(raw)
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>
    }
  } catch { /* ignore malformed arguments */ }
  return undefined
}

function inferToolKind(name: unknown): 'read' | 'search' | 'edit' | 'execute' | 'fetch' | 'other' {
  const lower = String(name || '').toLowerCase()
  if (lower === 'read' || lower === 'read_image' || lower === 'read_file' || lower === 'view_file' || lower === 'list_dir' || lower === 'ls') {
    return 'read'
  }
  if (lower === 'glob' || lower === 'grep' || lower === 'grep_search' || lower === 'find_by_name') {
    return 'search'
  }
  if (lower === 'write' || lower === 'edit' || lower === 'apply_patch' || lower === 'write_file' || lower === 'edit_file') {
    return 'edit'
  }
  if (lower === 'bash' || lower === 'shell' || lower === 'run_command') {
    return 'execute'
  }
  if (lower === 'web_fetch' || lower === 'web_search') {
    return 'fetch'
  }
  return 'other'
}

function extractToolLocations(rawInput: Record<string, unknown> | undefined): { path: string }[] | undefined {
  if (!rawInput || typeof rawInput !== 'object') return undefined
  const paths: string[] = []
  for (const key of ['file_path', 'path', 'target_file', 'FilePath', 'Path', 'TargetFile']) {
    const val = rawInput[key]
    if (typeof val === 'string' && val.startsWith('/')) paths.push(val)
  }
  if (paths.length === 0) return undefined
  return [...new Set(paths)].map(path => ({ path }))
}

async function activityUpdate(ctx: Context, event: SessionEvent, cancelled = false): Promise<SessionUpdate | undefined> {
  if (event.type === 'compaction/start') {
    return { sessionUpdate: 'compaction_update', compactionId: event.data.compactionId, status: 'in_progress' }
  }
  if (event.type === 'compaction/summary') {
    return { sessionUpdate: 'compaction_update', compactionId: event.data.compactionId, summary: await protocolContent(ctx, event.data.summary) }
  }
  if (event.type === 'compaction/end') {
    return event.data.error === undefined
      ? { sessionUpdate: 'compaction_update', compactionId: event.data.compactionId, status: 'completed' }
      : { sessionUpdate: 'compaction_update', compactionId: event.data.compactionId, status: cancelled ? 'cancelled' : 'failed', error: 'Compaction did not complete' }
  }
  if (event.type === 'tool/call') {
    const rawInput = parseToolRawInput((event.data as { arguments?: unknown }).arguments)
    const locations = extractToolLocations(rawInput)
    const kind = inferToolKind(event.data.name)
    return {
      sessionUpdate: 'tool_call_update',
      toolCallId: event.data.callId,
      name: event.data.name,
      title: event.data.name,
      kind,
      status: 'in_progress',
      ...rawInput === undefined ? {} : { rawInput },
      ...locations === undefined ? {} : { locations },
    } as SessionUpdate
  }
  if (event.type !== 'tool/result') return undefined
  const content = (await protocolContent(ctx, event.data.message.content)).map(block => ({ type: 'content' as const, content: block }))
  return { sessionUpdate: 'tool_call_update', toolCallId: event.data.message.toolCallId,
    status: event.data.message.isError === true ? (cancelled ? 'cancelled' : 'failed') : 'completed', content }
}
