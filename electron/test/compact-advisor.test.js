const test = require('node:test')
const assert = require('node:assert/strict')
const { panelBounds, isChatAction } = require('../main/compactAdvisor')

test('compact window stays on the work area at scaled and negative display coordinates', () => {
  const area = { x: -1920, y: -40, width: 1920, height: 1040 }
  assert.deepEqual(panelBounds(area, { x: 200, y: 950, width: 480 }, 250, 1.4),
    { x: -480, y: 650, width: 480, height: 350 })
  const small = { x: 16, y: 0, width: 375, height: 322 }
  assert.deepEqual(panelBounds(small, null, 500, 1.4), small)
  assert.equal(panelBounds(area, null, 136, 1).x, -504)
})

test('panel commands are versioned, sequenced and bounded', () => {
  const action = { type: 'edit', seq: 1, text: '', revision: 'valid' }
  for (const type of ['edit', 'send', 'stop', 'back', 'retry']) {
    assert.equal(isChatAction({ ...action, type }), true)
  }
  for (const change of [{ type: 'chat' }, { text: 'x'.repeat(32001) }, { seq: 0 }, { seq: 3.5 },
    { revision: null }, { revision: '' }, { text: {} }]) {
    assert.equal(isChatAction({ ...action, ...change }), false)
  }
})
