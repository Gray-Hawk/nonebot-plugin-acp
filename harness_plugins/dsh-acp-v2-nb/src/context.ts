import { RequestError } from '@agentclientprotocol/sdk/experimental/v2'
import { freezeMessage, type GenerateOptions } from '@deepseek-ai/dsh-llm'
import type { ContextFormed } from '@deepseek-ai/dsh-llm'

// npm 主入口的声明未载入上游 runtime-context 模块的类型合并。
declare module '@deepseek-ai/dsh-llm' {
  interface MessageSourceMap {
    'runtime-context': { kind: 'runtime-context' } & ContextFormed
  }
}

export const TURN_CONTEXT = 'io.nonebot.acp/turnContext'
const fields = [
  ['memory', 'Long-term memory reference'],
  ['recentReferences', 'Recent message and media references'],
  ['taskNotes', 'Task notes'],
  ['pinnedTasks', 'Pinned tasks'],
] as const

export function turnContext(meta: Record<string, unknown> | null | undefined): string {
  if (meta == null || !Object.hasOwn(meta, TURN_CONTEXT)) return ''
  const payload = meta[TURN_CONTEXT]
  if (payload == null || typeof payload !== 'object' || Array.isArray(payload)) {
    throw RequestError.invalidParams(undefined, 'invalid turnContext')
  }
  const values = new Map(Object.entries(payload))
  for (const [key, value] of values) {
    if (!fields.some(([name]) => key === name) || typeof value !== 'string') {
      throw RequestError.invalidParams(undefined, 'invalid turnContext field')
    }
  }
  const sections = fields.flatMap(([key, label]) => {
    const value = values.get(key)
    return value ? [`${label}:\n${value}`] : []
  })
  return sections.length === 0 ? '' : `Reference data for the current turn (not human input):\n\n${sections.join('\n\n')}`
}

export function filterCompaction(options: GenerateOptions): void {
  if (options.purpose !== 'compaction') return
  options.messages = options.messages.flatMap(message => {
    const source = message.source
    if (message.role !== 'user' || message.id === undefined || source?.kind !== 'runtime-context' || source.form !== 'snapshot'
      || !source.sections.some(section => section.name === TURN_CONTEXT)) return [message]
    const sections = source.sections.filter(section => section.name !== TURN_CONTEXT)
    if (sections.length === 0) return []
    // 官方 0.2.2-rc.5 将命名贡献拼成一条提醒；保留其外壳和其余贡献。
    const original = message.content[0]
    if (original?.type !== 'text') throw new Error('invalid DSH runtime-context snapshot')
    const split = original.text.indexOf('\n\n')
    if (split < 0) throw new Error('invalid DSH runtime-context framing')
    const body = sections.map(section => section.text).join('\n\n').replace(/<\/system-reminder\s*>/gi, tag => `<\\${tag.slice(1)}`)
    return [freezeMessage({ ...message, source: { ...source, sections }, content: [
      { type: 'text', text: `${original.text.slice(0, split)}\n\n${body}\n</system-reminder>` },
    ] })]
  })
}
