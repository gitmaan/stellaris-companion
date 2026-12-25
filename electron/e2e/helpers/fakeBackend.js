// Stands in for the Python backend, so that journeys can count its starts.
// Loaded with --require it redirects the app's spawn; run as a script it serves.
const fs = require('node:fs')
const http = require('node:http')
const childProcess = require('node:child_process')

const record = entry => fs.appendFileSync(process.env.E2E_FAKE_BACKEND_LOG, `${JSON.stringify(entry)}\n`)

function redirectSpawn() {
  const { spawn } = childProcess
  childProcess.spawn = (command, args, options) => (args?.includes('backend.electron_main')
    ? spawn(process.execPath, [__filename], { ...options, env: { ...options.env, ELECTRON_RUN_AS_NODE: '1' } })
    : spawn(command, args, options))
}

function serve() {
  const env = process.env
  const settings = {
    provider: env.STELLARIS_ADVISOR_PROVIDER, url: env.STELLARIS_ADVISOR_BASE_URL, key: env.STELLARIS_ADVISOR_API_KEY,
    model: env.STELLARIS_ADVISOR_MODEL, mode: env.STELLARIS_MODEL_ROUTING_MODE, player: env.STELLARIS_PLAYER_NAME,
  }
  record({ start: { ...settings } })
  const server = http.createServer(async (request, response) => {
    const send = (status, body) => {
      response.writeHead(status, { 'Content-Type': 'application/json' })
      response.end(JSON.stringify(body))
    }
    if (request.headers.authorization !== `Bearer ${env.STELLARIS_API_TOKEN}`) return send(401, {})
    if (request.url === '/api/advisor-model') {
      const chunks = []
      for await (const chunk of request) chunks.push(chunk)
      const body = JSON.parse(Buffer.concat(chunks))
      record({ apply: body })
      // The requested model names the fault to reproduce.
      if (body.model.startsWith('hang')) return undefined
      if (body.model.startsWith('crash')) return process.exit(1)
      if (body.model.startsWith('fail')) return send(500, {})
      settings.model = body.model
      settings.mode = body.model_routing_mode
      return send(200, { ok: true })
    }
    return send(200, {
      status: 'ok', instance_nonce: env.STELLARIS_BACKEND_INSTANCE_NONCE, save_loaded: true, precompute_ready: true,
      advisor_provider: settings.provider, advisor_model: settings.model, advisor_configured: true, ingestion: { stage: 'ready' },
    })
  })
  server.listen(0, '127.0.0.1', () => console.log(`STELLARIS_BACKEND_READY ${JSON.stringify({
    port: server.address().port, instance_nonce: env.STELLARIS_BACKEND_INSTANCE_NONCE,
  })}`))
}

if (process.env.STELLARIS_BACKEND_INSTANCE_NONCE) serve()
else redirectSpawn()
