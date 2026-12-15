import type { Context } from '@deepseek-ai/cordis'
import { installModelSelection, type AgentOptions, type AgentHandle, type AgentSetup } from '@deepseek-ai/dsh-agent'
import type { SessionId } from '@deepseek-ai/dsh-session'
import { AcpModelControl } from './model-control.ts'

interface OpenOptions {
  sessionId: SessionId
  cwd: string
  signal: AbortSignal
  agentOptions: AgentOptions
  setup: AgentSetup
}

/** 所有交互只使用 DSH 拥有的 Agent、会话和持久化日志。 */
export class AcpSession {
  readonly agent: AgentHandle['agent']
  private readonly model: AcpModelControl

  private constructor(ctx: Context, private readonly handle: AgentHandle) {
    this.agent = handle.agent
    this.model = new AcpModelControl(ctx.llm, this.agent.model)
  }

  static async create(ctx: Context, { sessionId, cwd, signal, agentOptions, setup }: OpenOptions) {
    const handle = await ctx.agents.create({ sessionId, meta: { cwd }, signal, agentOptions, setup: compose(setup) })
    return new AcpSession(ctx, handle)
  }
  static async resume(ctx: Context, { sessionId, signal, agentOptions, setup }: OpenOptions) {
    const handle = await ctx.agents.resume({ resumeSessionId: sessionId, signal, agentOptions, setup: compose(setup) })
    return new AcpSession(ctx, handle)
  }
  owns(agent: AgentHandle['agent']) { return this.agent === agent }
  ownsSession(session: AgentHandle['agent']['session']) { return this.agent.session === session }
  configOptions(signal: AbortSignal) { return this.model.options(signal) }
  setConfig(id: string, value: string, signal: AbortSignal) { return this.model.set(id, value, signal) }
  close(_reason: string) { return this.handle.dispose() }
}

function compose(setup: AgentSetup): AgentSetup {
  return (agentCtx, agent) => {
    installModelSelection(agentCtx)
    return setup(agentCtx, agent)
  }
}
