import assert from 'node:assert/strict'
import test from 'node:test'
import { ContentBlock } from '@agentclientprotocol/sdk/experimental/v2'
import { admitAcpPrompt, assistantBlockToAcp } from '../lib/content.js'

test('adjacent ACP text blocks preserve independent replay boundaries', async () => {
  const blocks = [{ type: 'text', text: 'alpha' }, { type: 'text', text: 'beta' }]
  const core = await admitAcpPrompt({}, undefined, blocks, false, new AbortController().signal)
  assert.deepEqual(core, blocks)
  assert.deepEqual(await Promise.all(core.map(block => assistantBlockToAcp({}, block))), blocks)
  assert(core.every(ContentBlock.isText))
})
