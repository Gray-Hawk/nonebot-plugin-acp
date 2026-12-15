import { createHash } from 'node:crypto'
import { validateHeaderName, validateHeaderValue } from 'node:http'
import { isAbsolute } from 'node:path'
import type { Agent } from '@deepseek-ai/dsh-agent'
import { createMcpToolDefinition } from '@deepseek-ai/dsh-mcp-client'
import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js'
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js'
import { ElicitRequestSchema, type ElicitRequestFormParams, type ElicitResult } from '@modelcontextprotocol/sdk/types.js'

export class AcpMcpConfigError extends Error {}

type Server = { name: string } & (
  | { type: 'http'; url: string; headers: readonly Entry[] }
  | { command: string; args: readonly string[]; env: readonly Entry[] }
)
type Entry = { name: string; value: string }
type Prepared = { name: string; open(): StdioClientTransport | StreamableHTTPClientTransport; secrets: string[] }
type Form = (params: ElicitRequestFormParams, signal: AbortSignal) => Promise<ElicitResult>
const timeout = 15_000

export function prepareAcpMcpServers(servers: readonly Server[], cwd: string): Prepared[] {
  const names = new Set<string>()
  return servers.map(server => {
    const { name } = server
    if (!name.trim() || /[\u0000-\u001f\u007f]/.test(name) || names.has(name)) throw new AcpMcpConfigError('invalid or duplicate MCP name')
    names.add(name)
    if ('type' in server) {
      const url = URL.parse(server.url)
      if (!url || !['http:', 'https:'].includes(url.protocol) || url.username || url.password) throw new AcpMcpConfigError('invalid MCP HTTP URL')
      const headers = new Headers()
      try {
        for (const entry of server.headers) {
          validateHeaderName(entry.name)
          validateHeaderValue(entry.name, entry.value)
          if (headers.has(entry.name)) throw new Error('duplicate header')
          headers.set(entry.name, entry.value)
        }
      } catch { throw new AcpMcpConfigError('invalid MCP headers') }
      return { name, secrets: server.headers.map(entry => entry.value),
        open: () => new StreamableHTTPClientTransport(url, { requestInit: { headers, redirect: 'error' },
          fetch: (input, init) => fetch(input, { ...init, signal: AbortSignal.any([
            AbortSignal.timeout(timeout), ...init?.signal ? [init.signal] : [],
          ]) }),
        }) }
    }
    if (!isAbsolute(server.command) || server.command.includes('\0') || server.args.some(value => value.includes('\0'))) throw new AcpMcpConfigError('invalid MCP stdio command')
    const env: Record<string, string> = Object.create(null)
    for (const { name: key, value } of server.env) {
      if (!key || /[=\0]/.test(key) || value.includes('\0') || Object.hasOwn(env, key)) throw new AcpMcpConfigError('invalid MCP stdio environment')
      env[key] = value
    }
    return { name, secrets: Object.values(env), open: () => new StdioClientTransport({
      command: server.command, args: [...server.args], env, cwd, stderr: 'ignore',
    }) }
  })
}

function toolName(server: string, tool: string): string {
  const raw = `mcp__${server}__${tool}`
  const safe = raw.replace(/[^A-Za-z0-9_-]/g, '_')
  return safe === raw && safe.length <= 64 ? safe
    : `${safe.slice(0, 51)}_${createHash('sha256').update(`${server}\0${tool}`).digest('hex').slice(0, 12)}`
}

export async function mountPreparedAcpMcpServers(agent: Agent, servers: readonly Prepared[], owner: AbortSignal, request: AbortSignal, form?: Form) {
  const ctx = agent.ctx
  const disposeAll: (() => Promise<void>)[] = []
  let unavailable = 0
  for (const server of servers) {
    const transport = server.open()
    const client = new Client({ name: 'dsh-acp-v2-nb', version: '0.1.0-rc.13' }, {
      capabilities: form ? { elicitation: { form: {} } } : {},
    })
    const disposers: (() => void)[] = []
    const session = new AbortController()
    const signal = AbortSignal.any([owner, session.signal])
    const startup = AbortSignal.any([signal, request])
    let disposed: Promise<void> | undefined
    const dispose = () => disposed ??= (async () => {
      session.abort()
      for (const unregister of disposers.splice(0)) unregister()
      try {
        if (transport instanceof StreamableHTTPClientTransport && transport.sessionId !== undefined) {
          await transport.terminateSession()
        }
      } finally { await client.close() }
    })()
    if (form) client.setRequestHandler(ElicitRequestSchema, async ({ params }, extra) => {
      if (params.mode === 'url') return { action: 'decline' }
      return form(params, AbortSignal.any([extra.signal, signal]))
    })
    // 原生 ToolsService 在构造时通过 systemPrompt.tools 注册其描述提供器。
    // scoped tools.register 同时保留模型可见性与原生执行、权限及日志。
    try {
      startup.throwIfAborted()
      await client.connect(transport, { signal: startup, timeout })
      if (client.getServerCapabilities()?.tools) {
        for (let cursor: string | undefined;;) {
          const page = await client.listTools(cursor === undefined ? {} : { cursor }, { signal: startup, timeout })
          for (const tool of page.tools) {
            disposers.push(ctx.tools.register(createMcpToolDefinition(ctx, {
              name: toolName(server.name, tool.name), rawName: tool.name, description: tool.description ?? '',
              inputSchema: tool.inputSchema, outputSchema: tool.outputSchema,
              taskRequired: tool.execution?.taskSupport === 'required',
              async call(args, exec) {
                try {
                  const result = await client.callTool({ name: tool.name, arguments: args }, undefined, { signal: AbortSignal.any([exec.signal, signal]), timeout })
                  if (!result.isError) return result
                  const content = Array.isArray(result.content) ? result.content : []
                  const error = content.flatMap(block => block.type === 'text' ? [String(block.text)] : []).join('\n')
                  return { isError: true, content: [{ type: 'text', text: redact(error, server.secrets) }] }
                } catch (error) {
                  throw new Error(redact(error instanceof Error ? error.message : String(error), server.secrets))
                }
              },
            }), { when: input => input.agent === agent }))
          }
          cursor = page.nextCursor
          if (cursor === undefined) break
        }
      }
      startup.throwIfAborted()
      const unmount = ctx.effect(() => dispose, 'dsh-acp-v2-nb.mcp')
      disposeAll.push(() => Promise.resolve(unmount()))
    } catch {
      ++unavailable
      await dispose().catch(() => {})
      if (startup.aborted) {
        await Promise.allSettled(disposeAll.map(close => close()))
        startup.throwIfAborted()
      }
    }
  }
  return { unavailable, dispose: async () => { await Promise.all(disposeAll.map(close => close())) } }
}

function redact(text: string, secrets: readonly string[]): string {
  for (const secret of secrets) {
    if (secret.length === 0) continue
    text = text.replaceAll(secret, '[REDACTED]')
    if (/^Bearer /i.test(secret)) text = text.replaceAll(secret.slice(7), '[REDACTED]')
  }
  return text
}
