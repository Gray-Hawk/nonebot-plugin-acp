import { ndJsonStream } from '@agentclientprotocol/sdk/experimental/v2'
import type { RawData, WebSocket } from 'ws'

/** 每条 WebSocket 文本消息承载一个 JSON-RPC 对象；不要求换行。 */
export function websocketStream(ws: WebSocket) {
  let cancelled = false
  const input = new ReadableStream<Uint8Array>({
    start(controller) {
      ws.once('close', () => { if (!cancelled) controller.close() })
      ws.on('error', () => ws.terminate())
      ws.on('message', (data: RawData, binary) => {
        if (cancelled) return
        if (binary) { ws.close(1003); return }
        const bytes = Array.isArray(data) ? Buffer.concat(data) : Buffer.isBuffer(data) ? data : Buffer.from(data)
        let line: string
        try { line = JSON.stringify(JSON.parse(bytes.toString('utf8'))) }
        catch { line = '!' } // 让 ACP SDK 以标准 JSON-RPC 错误响应无法解析的消息。
        controller.enqueue(Buffer.from(line + '\n'))
        if ((controller.desiredSize ?? 1) <= 0) ws.pause()
      })
    },
    pull() { ws.resume() },
    cancel() { cancelled = true; ws.terminate() },
  })
  const output = new WritableStream<Uint8Array>({
    write(bytes) {
      const text = Buffer.from(bytes).toString('utf8').trimEnd()
      return new Promise<void>((resolve, reject) => ws.send(text, error => error ? reject(error) : resolve()))
    },
  })
  const stream = ndJsonStream(output, input)
  const writer = stream.writable.getWriter()
  return { readable: stream.readable, writable: new WritableStream({
    write(frame) { return writer.write(frame) },
    async close() { await writer.close(); ws.close() },
    async abort(reason) { ws.terminate(); await writer.abort(reason) },
  }) }
}
