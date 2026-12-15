import assert from 'node:assert/strict'
import test from 'node:test'
import { once } from 'node:events'
import { WebSocket, WebSocketServer } from 'ws'
import { websocketStream } from '../lib/websocket.js'

test('one raw text WebSocket JSON message in each direction without newline delimiter', async () => {
  const server = new WebSocketServer({ host: '127.0.0.1', port: 0 })
  await once(server, 'listening')
  const accepted = once(server, 'connection')
  const client = new WebSocket(`ws://127.0.0.1:${server.address().port}`)
  try {
    await once(client, 'open')
    const [peer] = await accepted
    const stream = websocketStream(peer)
    const reader = stream.readable.getReader()
    const writer = stream.writable.getWriter()
    const incoming = { jsonrpc: '2.0', id: 1, method: 'initialize', params: {} }
    client.send(JSON.stringify(incoming))
    const msg = await reader.read()
    assert.deepEqual(msg.value, incoming)
    const output = { jsonrpc: '2.0', id: 1, result: { protocolVersion: 2 } }
    const delivered = once(client, 'message')
    await writer.write(output)
    const [bytes, binary] = await delivered
    assert.equal(binary, false)
    assert.deepEqual(JSON.parse(bytes.toString()), output)
    await writer.close()
    assert.equal((await reader.read()).done, true)
  } finally {
    client.terminate()
    for (const ws of server.clients) ws.terminate()
    server.close()
  }
})
