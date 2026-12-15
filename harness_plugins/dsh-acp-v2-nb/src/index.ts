import type { Context } from '@deepseek-ai/cordis'
import Schema from '@deepseek-ai/schemastery'
import { ndJsonStream } from '@agentclientprotocol/sdk/experimental/v2'
import { Readable, Writable } from 'node:stream'
import { isLoopbackHost } from '@deepseek-ai/dsh-host-webserver'
import { timingSafeEqual } from 'node:crypto'
import { WebSocketServer } from 'ws'
import { connectAcpV2 } from './v2.ts'
import { filterCompaction } from './context.ts'
import { websocketStream } from './websocket.ts'
import type {} from '@deepseek-ai/dsh-agent-preset-registry'
import type {} from '@deepseek-ai/dsh-system-prompt'
import type {} from '@deepseek-ai/dsh-session-persistence'
import type {} from '@deepseek-ai/dsh-user-approval'
import type {} from '@deepseek-ai/dsh-user-questions'

export const name = 'dsh-acp-v2-nb'
export const inject = ['agents', 'llm', 'sessionPersistence', 'sessions', 'systemPrompt', 'tools']

export interface AcpConfig {
  transport?: 'off' | 'stdio' | 'websocket'
  provider?: string
  model?: string
  sessionListPageSize?: number
  websocketPath?: string
  websocketTokenEnv?: string
}

export const Config: Schema<AcpConfig> = Schema.object({
  transport: Schema.union([Schema.const('off'), Schema.const('stdio'), Schema.const('websocket')]).default('off'),
  provider: Schema.string().default(''),
  model: Schema.string().default(''),
  sessionListPageSize: Schema.natural().min(1).default(100),
  websocketPath: Schema.string().default('/acp'),
  websocketTokenEnv: Schema.string().default('DSH_ACP_V2_WS_TOKEN'),
})

function stream(input: Readable, output: Writable) {
  return ndJsonStream(Writable.toWeb(output) as WritableStream<Uint8Array>, Readable.toWeb(input) as ReadableStream<Uint8Array>)
}

export function apply(ctx: Context, config: AcpConfig): void {
  if (!config.transport || config.transport === 'off') return
  ctx.on('llm/stream', (options, next) => {
    filterCompaction(options)
    return next()
  })
  if (config.transport === 'stdio') {
    ctx.inject(['acpAppStartup'], scope => {
      scope.effect(() => connectAcpV2(scope, config, stream(process.stdin, process.stdout)), 'dsh-acp-v2-nb.stdio')
    })
    return
  }
  ctx.inject(['webServer'], scope => {
    const web = scope.webServer
    if (!isLoopbackHost(web.host)) throw new Error('ACP WebSocket requires a loopback bind')
    const path = config.websocketPath ?? '/acp'
    if (!/^\/[a-zA-Z0-9/_-]+$/.test(path)) throw new Error('invalid ACP WebSocket path')
    const token = process.env[config.websocketTokenEnv ?? 'DSH_ACP_V2_WS_TOKEN']
    if (!token || token === '[REDACTED]' || !/^[\x21-\x7e]{32,}$/.test(token)) {
      throw new Error('ACP WebSocket requires a configured bearer token of at least 32 characters')
    }
    const expected = Buffer.from(`Bearer ${token}`)
    const wss = new WebSocketServer({ noServer: true, maxPayload: 16 * 1024 * 1024 })
    const live = new Set<() => Promise<void>>()
    const unregister = web.registerUpgrade({ path, handler(req, socket, head) {
      // registerUpgrade 不经过独立的 /api 信任检查；本入口只接受本地持令牌的非浏览器客户端。
      const given = Buffer.from(req.headers.authorization ?? '')
      const host = req.headers.host === undefined ? undefined : URL.parse(`http://${req.headers.host}`)?.hostname
      const localHost = host !== undefined && (host === 'localhost' || host === '[::1]' || isLoopbackHost(host))
      if (!localHost || req.headers.origin !== undefined || given.length !== expected.length || !timingSafeEqual(given, expected)) {
        socket.end('HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
        return
      }
      wss.handleUpgrade(req, socket, head, ws => {
        const stop = connectAcpV2(scope, config, websocketStream(ws))
        live.add(stop)
        ws.on('close', () => { void stop().catch(() => {}).finally(() => live.delete(stop)) })
      })
    } })
    scope.effect(() => async () => {
      unregister()
      for (const ws of wss.clients) ws.terminate()
      await Promise.allSettled([...live].map(stop => stop()))
      wss.close()
    }, 'dsh-acp-v2-nb.websocket')
  })
}
