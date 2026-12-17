// Standalone compatibility trial. No app import, backend, save or provider connection.
const http = require('node:http')
const { randomBytes, randomInt } = require('node:crypto')
const { once } = require('node:events')
const fs = require('node:fs')
const path = require('node:path')

function staticFiles(root = path.resolve(__dirname, '../../electron/renderer/dist')) {
  const manifest = JSON.parse(fs.readFileSync(path.join(root, '.vite/manifest.json')))
  const entry = manifest['compact.html']
  const files = new Map()
  // Serve only the compact entry's static dependencies. No directory serving.
  const types = { '.js': 'text/javascript', '.css': 'text/css', '.woff2': 'font/woff2' }
  const entries = new Set(['compact.html'])
  for (const key of entries) {
    const item = manifest[key]
    for (const dependency of item.imports || []) entries.add(dependency)
    for (const file of [item.file, ...(item.assets || []), ...(item.css || [])]) {
      if (!/^assets\/[\w-]+\.(js|css|woff2)$/.test(file)) throw Error('Unexpected build asset')
      files.set('/' + file, [types[path.extname(file)], fs.readFileSync(path.join(root, file))])
    }
  }
  const html = '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">' +
    '<title>Advisor browser trial</title><link rel="stylesheet" href="/' + entry.css[0] + '">' +
    '<link rel="stylesheet" href="/trial.css"><div id="root"><section><h1>Browser trial</h1>' +
    '<p>Simulated answers only. Use TEST. Never enter personal information.</p>' +
    '<button>Pair this tab</button><p role="status"></p></section></div>' +
    '<script type="module" data-entry="/' + entry.file + '" src="/trial.js"></script></html>'
  files.set('/', ['text/html; charset=utf-8', html])
  files.set('/trial.js', ['text/javascript', fs.readFileSync(path.join(__dirname, 'trial.js'))])
  files.set('/trial.css', ['text/css', 'section{padding:20px} .controls{display:none} header{display:block} small{margin-top:6px}'])
  return files
}

async function start({ files = staticFiles(), ttl = 600000, pairingMs = 60000, interval = 2000 } = {}) {
  let origin, pending, token, timer, active
  let attempts = 0
  let sequence = 0
  const secret = () => randomBytes(32).toString('base64url')
  function approve(code) {
    if (!pending || pending.approved) return false
    if (Date.now() >= pending.until || code !== pending.code) {
      pending = null
      return false
    }
    pending.approved = true
    return true
  }
  function revoke() {
    pending = token = null
    if (active) active.end('revoked')
  }
  const server = http.createServer((req, res) => {
    res.setHeader('Cache-Control', 'no-store')
    res.setHeader('Referrer-Policy', 'no-referrer')
    res.setHeader('X-Content-Type-Options', 'nosniff')
    res.setHeader('Cross-Origin-Resource-Policy', 'same-origin')
    res.setHeader('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    const send = (status, data = {}) => res.writeHead(status, { 'Content-Type': 'application/json' }).end(JSON.stringify(data))
    if ('http://' + req.headers.host !== origin || (req.headers.origin && req.headers.origin !== origin)) return send(403)
    if (req.method === 'GET') {
      const file = files.get(req.url)
      if (!file) return send(404)
      return res.writeHead(200, { 'Content-Type': file[0] }).end(file[1])
    }
    // The test never transmits what the player typed. All POST bodies are empty.
    if (req.method !== 'POST' || req.headers.origin !== origin || req.headers['x-trial'] !== '1' ||
        req.headers['transfer-encoding'] || Number(req.headers['content-length'] || 0) !== 0) return send(403)
    if (pending && Date.now() >= pending.until) pending = null
    if (req.url === '/pair') {
      if (pending || token || attempts >= 5) return send(409)
      attempts++
      pending = { code: String(randomInt(100000, 1000000)), proof: secret(), until: Date.now() + pairingMs }
      return send(200, { code: pending.code, proof: pending.proof })
    }
    if (req.url === '/claim') {
      if (!pending || req.headers.authorization !== 'Bearer ' + pending.proof) return send(403)
      if (!pending.approved) return send(202)
      pending = null
      token = secret()
      sequence = 0
      return send(200, { token })
    }
    if (!token || req.headers.authorization !== 'Bearer ' + token) return send(403)
    if (req.url === '/disconnect') { revoke(); return send(200) }
    if (req.url === '/stop') {
      if (!active || req.headers['x-turn'] !== String(sequence)) return send(409)
      active.end('stopped')
      return send(200)
    }
    if (req.url !== '/sample') return send(404)
    if (active || req.headers['x-turn'] !== String(sequence + 1)) return send(409)
    sequence++
    res.writeHead(200, { 'Content-Type': 'application/x-ndjson' })
    const write = text => res.write(JSON.stringify(text) + '\n')
    const finish = status => {
      clearTimeout(middle)
      clearTimeout(last)
      if (active?.end !== finish) return
      active = null
      if (!res.destroyed) { write({ status }); res.end() }
    }
    active = { end: finish }
    const middle = setTimeout(() => write({ text: ' Update 2 of 3.' }), interval)
    const last = setTimeout(() => { write({ text: ' Update 3 of 3.' }); finish('complete') }, interval * 2)
    res.on('close', () => finish('closed'))
    write({ text: 'Update 1 of 3.' })
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  origin = 'http://127.0.0.1:' + server.address().port
  function close() {
    clearTimeout(timer)
    revoke()
    server.close()
    server.closeAllConnections()
  }
  timer = setTimeout(close, ttl)
  return { origin, approve, revoke, close, server }
}

module.exports = { start, staticFiles }

if (require.main === module) {
  start().then(({ origin, approve, revoke, close, server }) => {
    const input = require('node:readline').createInterface({ input: process.stdin, output: process.stdout })
    console.log('Synthetic trial only. Open', origin, 'and select Pair. Type the code shown in your tab within 60 seconds.')
    console.log('Type revoke to disconnect, or quit to exit. The trial ends after ten minutes.')
    input.on('line', line => {
      if (line === 'quit') return close()
      if (line === 'revoke') { revoke(); console.log('Disconnected'); return }
      console.log(approve(line.trim()) ? 'Approved' : 'Denied or expired')
    })
    input.on('close', () => { if (server.listening) close() })
    server.on('close', () => input.close())
  })
}
