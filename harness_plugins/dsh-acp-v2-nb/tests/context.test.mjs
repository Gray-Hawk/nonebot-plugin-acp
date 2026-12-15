import test from 'node:test'
import assert from 'node:assert/strict'
import { turnContext, TURN_CONTEXT } from '../lib/context.js'

test('only the four explicitly typed namespaced fields render as references', () => {
  assert.equal(turnContext({ unrelated: { key: 1 } }), '')
  assert.equal(turnContext({ [TURN_CONTEXT]: { taskNotes: '' } }), '')
  const text = turnContext({ [TURN_CONTEXT]: { memory: 'one', taskNotes: 'two', pinnedTasks: 'three', recentReferences: 'four' } })
  assert.match(text, /Long-term memory reference:\none/)
  assert.match(text, /Recent message and media references:\nfour/)
  assert.match(text, /Task notes:\ntwo/)
  assert.match(text, /Pinned tasks:\nthree/)
  for (const bad of [null, [], 'text', { memory: 2 }, { systemPrompt: 'text' }]) {
    assert.throws(() => turnContext({ [TURN_CONTEXT]: bad }), { code: -32602 })
  }
})
