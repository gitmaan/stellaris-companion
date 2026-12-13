const test = require('node:test')
const assert = require('node:assert/strict')
const { start } = require('../../scripts/steam-check.cjs')

test('Steam diagnostic serves fixed events locally without exposing app endpoints', async t => {
  const { origin, close } = await start()
  t.after(close)
  assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/)
  assert.equal((await fetch(origin + '/api/chat')).status, 404)
  const headers = { 'Content-Type': 'application/json', 'X-Advisor-Fixture': '1', origin }
  const send = h => fetch(origin + '/sample', { method: 'POST', body: '{}', headers: h })
  assert.equal((await send({ ...headers, origin: 'https://example.org' })).status, 403)
  const response = await send(headers)
  assert.equal(response.status, 200)
  assert.equal((await send(headers)).status, 429)
  const reader = response.body.getReader()
  assert.equal(new TextDecoder().decode((await reader.read()).value), '{"step":1}\n')
  await reader.cancel()
})
