/** Standard ACP v2 Preview on the explicitly selected stdio profile. */
import type { Context } from '@deepseek-ai/cordis'
import type { Agent } from '@deepseek-ai/dsh-agent'
import { randomUUID } from 'node:crypto'
import { isAbsolute } from 'node:path'
import { brandString } from '@deepseek-ai/dsh-brand'
import type { SessionId } from '@deepseek-ai/dsh-session'
import type { AskUserQuestionAnswer, AskUserQuestionItem } from '@deepseek-ai/dsh-user-questions/types'
import {
  agent, assertSupportedMcpServers, ContentBlock, CreateElicitationResponse, ElicitationPropertySchema, McpServer, methods, PROTOCOL_VERSION, RequestError,
  type AgentConnection, type ListSessionsRequest, type NewSessionRequest, type ResumeSessionRequest,
  type ReplayFrom, type SessionConfigOption, type McpCapabilities, type SessionUpdate, type Stream,
} from '@agentclientprotocol/sdk/experimental/v2'
import manifest from '../package.json' with { type: 'json' }
import {
  compareSessionIds, decodeSessionListCursor, encodeSessionListCursor, isAfterSessionListCursor,
  sameDirectory,
} from './directories.ts'
import type { AcpConfig } from './index.ts'
import { AcpSession } from './session.ts'
import { AcpV2Turn } from './v2-turn.ts'
import { TURN_CONTEXT } from './context.ts'
import { supportsAcpImagePrompts } from './content.ts'
import { AcpMcpConfigError, mountPreparedAcpMcpServers, prepareAcpMcpServers } from './mcp.ts'

/** Connect one beta.4 client to DSH-owned sessions and persistence.
 * @param ctx - ACP plugin context owning the connection and its sessions.
 * @param config - provider/model and session list configuration.
 * @param stream - a stdio or WebSocket transport.
 */
interface DefaultModelSelection {
  provider?: string
  model?: string
  reasoningEffort?: unknown
}

function resolveDefaultModel(ctx: Context, config: AcpConfig): { provider: string; model: string; reasoningEffort?: unknown } {
  const getter = (ctx as unknown as {
    get?: (name: string) => { currentSelection?: () => DefaultModelSelection | undefined } | undefined
  }).get
  const selection = getter?.call(ctx, 'agentDefaultModel')?.currentSelection?.()
  const provider = config.provider || selection?.provider || 'deepseek-official'
  const model = config.model || selection?.model || 'deepseek-v4-flash'
  const reasoningEffort = selection?.reasoningEffort
  return { provider, model, ...(reasoningEffort === undefined ? {} : { reasoningEffort }) }
}

export function connectAcpV2(ctx: Context, config: AcpConfig, stream: Stream): () => Promise<void> {
  const persistence = ctx.sessionPersistence
  const active = new Map<SessionId, AcpV2Turn>()
  const opening = new Set<SessionId>()
  const pageSize = config.sessionListPageSize ?? 100
  const mcp: McpCapabilities = { stdio: {}, http: {} }
  let connection: AgentConnection
  let stopping: Promise<void> | undefined
  let imageEnabled = false
  const lifetime = new AbortController()
  const listeners: (() => void)[] = []

  function notify(sessionId: SessionId, update: SessionUpdate): Promise<void> {
    return connection.client.notify(methods.client.session.update, { sessionId, update })
  }

  async function attachMcp(turn: AcpV2Turn, servers: ReturnType<typeof validateSetup>['servers'], setupSignal: AbortSignal) {
    const { request } = await connection.initialized
    const sessionId = turn.record.agent.session.id
    await turn.replaceMcp(signal => mountPreparedAcpMcpServers(turn.record.agent, servers,
      AbortSignal.any([signal, lifetime.signal]), setupSignal,
      request.capabilities?.elicitation?.form == null ? undefined : async (params, signal) => {
        const { type, properties, required } = params.requestedSchema
        const projected = Object.fromEntries(Object.entries(properties).map(([name, property]) => [name, validateFormProperty(property)]))
        const reply = await turn.ask(signal, cancellationSignal => connection.client.request(methods.client.elicitation.create, {
          sessionId, mode: 'form', message: params.message, requestedSchema: { type, properties: projected, ...(required === undefined ? {} : { required }) },
        }, { cancellationSignal, stopWaitingOnCancel: true }))
        if (CreateElicitationResponse.isDecline(reply)) return { action: 'decline' }
        if (!CreateElicitationResponse.isAccept(reply)) return { action: 'cancel' }
        if (reply.content == null) return { action: 'accept' }
        const content = Object.fromEntries(Object.entries(reply.content).map(([key, value]) => [key, primitiveFormValue(value)]))
        return { action: 'accept', content }
      }))
  }

  function options(record: AcpSession, signal: AbortSignal): Promise<SessionConfigOption[]> {
    return record.configOptions(signal)
  }

  function validateSetup(params: NewSessionRequest | ResumeSessionRequest) {
    if (!isAbsolute(params.cwd)) throw RequestError.invalidParams(undefined, 'cwd must be absolute')
    // An unadvertised additionalDirectories field never changes the workspace.
    const prompt = params.systemPrompt
    if (prompt != null && prompt.mode !== 'append') {
      throw RequestError.invalidParams(undefined, 'systemPrompt supports append mode only')
    }
    const instructions = prompt?.content.map(block => {
      if (!ContentBlock.isText(block)) throw RequestError.invalidParams(undefined, 'systemPrompt requires text blocks')
      return block.text
    }).join('\n\n')
    assertSupportedMcpServers(params.mcpServers, mcp)
    function standardServer(server: McpServer) {
      if (McpServer.isHttp(server)) return { type: 'http' as const, name: server.name, url: server.url, headers: server.headers ?? [] }
      if (McpServer.isStdio(server)) return { name: server.name, command: server.command, args: server.args ?? [], env: server.env ?? [] }
      throw RequestError.invalidParams(undefined, 'unsupported MCP transport')
    }
    try {
      const servers = prepareAcpMcpServers((params.mcpServers ?? []).map(standardServer), params.cwd)
      return { servers, instructions }
    } catch (error: unknown) {
      if (error instanceof AcpMcpConfigError) throw RequestError.invalidParams(undefined, 'invalid MCP declaration')
      throw error
    }
  }

  async function activate(sessionId: SessionId, cwd: string, signal: AbortSignal, resume: boolean, text = ''): Promise<AcpV2Turn> {
    signal.throwIfAborted()
    const instructions = { text, turnContext: '' }
    const setup = async (agentCtx: Context, owner: Agent) => {
      const presets = agentCtx.get('agentPresets')
      if (presets !== undefined) await presets.mount(agentCtx, 'standard')
      const registry = agentCtx.systemPrompt
      registry.section({ name: 'acp:client-system-prompt',
        order: registry.getSectionOrder('DEPLOYMENT_PERSONA_SUFFIX') + 1,
        text: ({ scope }) => scope === owner ? instructions.text : '', interpolate: false })
      registry.context({ name: TURN_CONTEXT, order: registry.getContextOrder('WEB_SURFACE') + 1,
        text: ({ scope }) => scope === owner ? instructions.turnContext : '', interpolate: false, required: true })
    }
    signal = AbortSignal.any([signal, lifetime.signal])
    const { provider, model, reasoningEffort } = resolveDefaultModel(ctx, config)
    const agentOptions = {
      ...provider === undefined ? {} : { provider },
      ...model === undefined ? {} : { model },
      ...reasoningEffort === undefined ? {} : { reasoningEffort },
    } as Record<string, unknown>
    const args = { sessionId, cwd, signal, agentOptions, setup }
    const record = await (resume ? AcpSession.resume(ctx, args) : AcpSession.create(ctx, args))
    try {
      signal.throwIfAborted()
      await ctx.sessions.flush(record.agent.session)
      const turn = new AcpV2Turn(ctx, record, update => notify(sessionId, update), imageEnabled, instructions)
      if (resume) turn.restore(await history(sessionId, signal))
      signal.throwIfAborted()
      active.set(sessionId, turn)
      return turn
    } catch (error: unknown) {
      await record.close('ACP setup failed')
      throw error
    }
  }

  async function close(sessionId: SessionId): Promise<void> {
    const turn = active.get(sessionId)
    if (turn === undefined) return
    try {
      try { await turn.shutdown() } finally { await turn.record.close('ACP session closed') }
    } finally {
      if (active.get(sessionId) === turn) active.delete(sessionId)
    }
  }

  async function list(params: ListSessionsRequest, signal: AbortSignal) {
    const { cwd } = params
    if (cwd != null && !isAbsolute(cwd)) throw RequestError.invalidParams(undefined, 'cwd must be absolute')
    const cursor = (() => {
      try {
        return decodeSessionListCursor(params.cursor)
      } catch (_invalidCursor) {
        throw RequestError.invalidParams(undefined, 'invalid cursor')
      }
    })()
    const headers = new Map((await persistence.list({ signal })).map(({ header }) => [header.id, header]))
    for (const [id, turn] of active) headers.set(id, turn.record.agent.session.header)
    const rows = await Promise.all([...headers.values()].map(async header => {
      if (header.origin === 'subagent' || header.cwd == null || !isAbsolute(header.cwd)) return undefined
      if (cwd != null && !await sameDirectory(header.cwd, cwd)) return undefined
      return { sessionId: header.id, cwd: header.cwd, createdAt: header.createdAt }
    }))
    const remaining = rows.filter(row => row !== undefined)
      .sort((left, right) => right.createdAt - left.createdAt || compareSessionIds(left.sessionId, right.sessionId))
      .filter(row => cursor === undefined || isAfterSessionListCursor(row, cursor))
    const page = remaining.slice(0, pageSize)
    const next = remaining.length > page.length ? page.at(-1) : undefined
    return {
      sessions: page.map(({ sessionId, cwd: directory }) => ({ sessionId, cwd: directory })),
      ...next === undefined ? {} : { nextCursor: encodeSessionListCursor(next) },
    }
  }

  function assertReplayMode(replay: ReplayFrom | null | undefined): void {
    if (replay != null && replay.type !== 'start') throw RequestError.invalidParams(undefined, 'unsupported replay cursor')
  }

  async function history(sessionId: SessionId, signal: AbortSignal) {
    const reader = await persistence.open(sessionId, 'read', { signal })
    try {
      return (await reader.read()).events
    } finally {
      await reader.close()
    }
  }

  listeners.push(ctx.on('session/event', (session, event) => {
    const turn = active.get(session.id)
    if (turn?.record.ownsSession(session) === true) turn.event(event)
  }))
  listeners.push(ctx.on('agent/status', ({ agent: owner, status }) => {
    const turn = active.get(owner.session.id)
    if (turn?.record.owns(owner) === true && status === 'running') turn.running()
  }))
  listeners.push(ctx.on('agent/assistant-stream', ({ agent: owner, frame }) => {
    const turn = active.get(owner.session.id)
    if (turn?.record.owns(owner) === true) turn.frame(frame)
  }))
  listeners.push(ctx.on('commands/change', () => {
    for (const turn of active.values()) turn.commandsChanged()
  }))
  listeners.push(ctx.on('approval/request', (request, next) => {
    const turn = active.get(request.agent.session.id)
    if (turn?.record.owns(request.agent) !== true) return next()
    const options = [
      { optionId: 'allow-once', name: 'Allow once', kind: 'allow_once' as const },
      { optionId: 'reject-once', name: 'Reject', kind: 'reject_once' as const },
    ]
    return turn.ask(request.signal, signal => connection.client.request(methods.client.session.requestPermission, {
      sessionId: request.agent.session.id,
      title: `Allow ${request.toolName}?`,
      ...request.reason === undefined ? {} : { description: request.reason },
      ...request.callId === undefined ? {} : {
        subject: { type: 'tool_call' as const, toolCall: { toolCallId: request.callId, name: request.toolName } as { toolCallId: string } },
      },
      options,
    }, { cancellationSignal: signal, stopWaitingOnCancel: true })).then(({ outcome }) => {
      if (outcome.outcome === 'cancelled') return 'cancelled'
      return outcome.outcome === 'selected' && outcome.optionId === 'allow-once' ? 'allowed-once' : 'rejected'
    }, () => 'cancelled')
  }))
  listeners.push(ctx.on('user-questions/request', async (request, next): Promise<AskUserQuestionAnswer> => {
    if (request.agent === undefined) return next()
    const sessionId = request.agent.session.id
    const turn = active.get(sessionId)
    if (turn?.record.owns(request.agent) !== true) return next()
    const { request: init } = await connection.initialized
    if (init.capabilities?.elicitation?.form == null || request.questions.some(question => question.intent?.kind === 'approval')) return next()
    const fields = Object.fromEntries(request.questions.map(question => [question.id, formProperty(question)]))
    const result = await turn.ask(request.signal, signal => connection.client.request(methods.client.elicitation.create, {
      sessionId, mode: 'form', message: request.questions.length === 1 ? (request.questions[0]?.question ?? 'Input needed') : 'Input needed',
      ...request.wait === undefined ? {} : { toolCallId: request.wait.callId },
      requestedSchema: { type: 'object', properties: fields, required: Object.keys(fields) },
    }, { cancellationSignal: signal, stopWaitingOnCancel: true }))
    if (CreateElicitationResponse.isDecline(result)) return { answers: [] }
    if (!CreateElicitationResponse.isAccept(result)) throw RequestError.requestCancelled()
    const answers = result.content
    if (answers == null || typeof answers !== 'object') throw RequestError.invalidParams(undefined, 'missing form answers')
    return { answers: request.questions.map(question => formAnswer(question, Object.hasOwn(answers, question.id) ? answers[question.id] : undefined)) }
  }))

  const app = agent({ name: manifest.name })
    .onRequest(methods.agent.initialize, async () => {
      const resolved = resolveDefaultModel(ctx, config)
      imageEnabled = await supportsAcpImagePrompts(ctx, resolved.provider, resolved.model)
      return {
        protocolVersion: PROTOCOL_VERSION,
        info: { name: manifest.name, version: manifest.version },
        capabilities: { session: { mcp, systemPrompt: {}, prompt: { ...(imageEnabled ? { image: {} } : {}), _meta: { [TURN_CONTEXT]: { version: 1 } } } } },
      }
    })
    .onRequest(methods.agent.session.new, async ({ params, signal }) => {
      const { servers, instructions } = validateSetup(params)
      const sessionId = brandString<SessionId>(randomUUID())
      const turn = await activate(sessionId, params.cwd, signal, false, instructions)
      try {
        await attachMcp(turn, servers, signal)
        return { sessionId, configOptions: await options(turn.record, signal), availableCommands: turn.commands() }
      } catch (error: unknown) {
        await close(sessionId)
        throw error
      }
    })
    .onRequest(methods.agent.session.list, ({ params, signal }) => list(params, signal))
    .onRequest(methods.agent.session.resume, async ({ params, signal }) => {
      const { servers, instructions } = validateSetup(params)
      assertReplayMode(params.replayFrom)
      const sessionId = brandString<SessionId>(params.sessionId)
      if (opening.has(sessionId)) throw RequestError.invalidParams(undefined, 'session resume already in progress')
      opening.add(sessionId)
      const existing = active.get(sessionId)
      try {
        const replay = params.replayFrom?.type === 'start'
        const checkDirectory = async (cwd: string | undefined): Promise<void> => {
          if (!await sameDirectory(cwd, params.cwd)) throw RequestError.invalidParams(undefined, 'cwd does not match session')
        }
        if (existing !== undefined) {
          const cutoff = existing.record.agent.session.seq
          if (!replay) await checkDirectory(existing.record.agent.session.header.cwd)
          const synchronize = existing.synchronize(replay ? async () => {
            await checkDirectory(existing.record.agent.session.header.cwd)
            await ctx.sessions.flush(existing.record.agent.session)
            return (await history(sessionId, signal)).filter(event => event.seq < cutoff)
          } : undefined, async () => {
            await attachMcp(existing, servers, signal)
            if (instructions !== undefined) existing.instructions.text = instructions
          })
          await synchronize
          return { configOptions: await options(existing.record, signal), availableCommands: existing.commands() }
        }
        const stored = (await persistence.stat(sessionId, { signal }))?.header
        if (stored?.origin === 'subagent') throw RequestError.invalidParams(undefined, 'cannot resume a child session')
        if (stored === undefined) throw RequestError.sessionNotFound(sessionId)
        await checkDirectory(stored.cwd)
        const turn = await activate(sessionId, params.cwd, signal, true, instructions)
        const configOptions = await options(turn.record, signal)
        await turn.synchronize(replay ? () => history(sessionId, signal) : undefined,
          () => attachMcp(turn, servers, signal))
        return { configOptions, availableCommands: turn.commands() }
      } catch (error: unknown) {
        if (existing === undefined) await close(sessionId)
        throw error
      } finally {
        opening.delete(sessionId)
      }
    })
    .onRequest(methods.agent.session.setConfigOption, async ({ params, signal }) => {
      const turn = active.get(brandString<SessionId>(params.sessionId))
      if (turn === undefined) throw RequestError.sessionNotFound(params.sessionId)
      const record = turn.record
      if (params.type !== 'id' || typeof params.value !== 'string') throw RequestError.invalidParams()
      try {
        await record.setConfig(params.configId, params.value, signal)
      } catch (_invalidOption) {
        throw RequestError.invalidParams(undefined, 'invalid config option or value')
      }
      const configOptions = await options(record, signal)
      await notify(record.agent.session.id, { sessionUpdate: 'config_option_update', configOptions })
      return { configOptions }
    })
    .onRequest(methods.agent.session.close, async ({ params }) => {
      await close(brandString<SessionId>(params.sessionId))
      return {}
    })
    .onRequest(methods.agent.session.prompt, ({ params, signal }) => {
      const turn = active.get(brandString<SessionId>(params.sessionId))
      if (turn === undefined) throw RequestError.sessionNotFound(params.sessionId)
      return turn.submit(params, signal)
    })
    .onNotification(methods.agent.session.cancel, ({ params }) => {
      active.get(brandString<SessionId>(params.sessionId))?.cancel()
    })
  connection = app.connect(stream)
  const quiesce = (): Promise<void> => stopping ??= (async () => {
    lifetime.abort()
    try {
      const settled = await Promise.allSettled([...active.keys()].map(close))
      if (settled.some(result => result.status === 'rejected')) throw new Error('ACP session teardown failed')
    } finally {
      for (const dispose of listeners) dispose()
    }
  })()
  void connection.closed.then(quiesce, quiesce).catch(() => ctx.logger.warn('ACP v2 session teardown failed'))
  return () => {
    connection.close()
    return quiesce()
  }
}

function validateFormProperty(value: unknown): ElicitationPropertySchema {
  // SDK guards take its public type but validate the full payload at runtime.
  const shape = value as ElicitationPropertySchema
  const types = ElicitationPropertySchema
  if (types.isString(shape) || types.isInteger(shape) || types.isNumber(shape) || types.isBoolean(shape) || types.isArray(shape)) return shape
  throw RequestError.invalidParams(undefined, 'MCP field is not representable as an ACP form property')
}

function primitiveFormValue(value: unknown): string | number | boolean | string[] {
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return value
  if (Array.isArray(value) && value.every((item: unknown): item is string => typeof item === 'string')) return value
  throw RequestError.invalidParams(undefined, 'ACP answer is not representable as an MCP form value')
}

function formProperty(question: AskUserQuestionItem): ElicitationPropertySchema {
  const labels = (question.options ?? []).map(option => option.label)
  const info = { title: question.question, ...(question.detail === undefined ? {} : { description: question.detail }) }
  if (question.multiSelect === true && labels.length > 0) return { type: 'array', items: { type: 'string', enum: labels }, ...info }
  return { type: 'string', ...(labels.length === 0 ? {} : { enum: labels }), ...info }
}

function formAnswer(question: AskUserQuestionItem, answer: unknown): AskUserQuestionAnswer['answers'][number] {
  const labels = (question.options ?? []).map(option => option.label)
  if (labels.length === 0 && typeof answer === 'string') return { id: question.id, selected: [], custom: answer }
  if (question.multiSelect === true && labels.length > 0 && Array.isArray(answer) && answer.every(item => typeof item === 'string' && labels.includes(item))) {
    return { id: question.id, selected: answer }
  }
  if (question.multiSelect !== true && typeof answer === 'string' && labels.includes(answer)) return { id: question.id, selected: [answer] }
  throw RequestError.invalidParams(undefined, 'invalid form answer')
}
