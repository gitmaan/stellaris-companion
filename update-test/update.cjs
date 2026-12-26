// Published 1.3.0 -> its own updater -> published beta. Fake keys, invented save, no AI calls.
const fs = require('fs'), path = require('path'), os = require('os'), cp = require('child_process')
const { _electron } = require('@playwright/test')
const EXE = process.env.APP_EXE, WIN = process.platform === 'win32', TARGET = '1.4.0-beta.1'
const OUT = path.join(__dirname, 'out'), SAVES = path.join(os.tmpdir(), 'sc-saves'); fs.mkdirSync(OUT, { recursive: true }); fs.mkdirSync(path.join(SAVES, 'aurora'), { recursive: true })
const KEYS = { googleApiKey: 'AIzaFAKE-google-key-000000000001', openRouterApiKey: 'sk-or-FAKE-0000000000000002', deepSeekApiKey: 'sk-ds-FAKE-0000000000000003', discordToken: 'FAKE.discord.token.00000004' }
const SK = { googleApiKey: 'google-api-key', openRouterApiKey: 'openrouter-api-key', deepSeekApiKey: 'deepseek-api-key', discordToken: 'discord-token' }
const sleep = ms => new Promise(r => setTimeout(r, ms)); let bad = 0; const log = []
const ok = (n, c, x = '') => { if (!c) bad++; console.log((c ? 'PASS ' : 'FAIL ') + n + (x !== '' ? '  ' + JSON.stringify(x) : '')) }
const py = (code, ...a) => cp.execFileSync(WIN ? 'python' : 'python3', ['-c', code, ...a]).toString()
const save = (name, date, energy) => py(`
import sys, zipfile, os
f, date, energy = sys.argv[1:]
with zipfile.ZipFile(f + '.tmp', 'w', zipfile.ZIP_DEFLATED) as z:
    z.writestr('meta', f'name="Aurora Union"\\ndate="{date}"\\nversion="Pegasus v4.4.6"\\nrequired_dlcs={{}}\\n')
    z.writestr('gamestate', f'date="{date}"\\nversion="Pegasus v4.4.6"\\nplayer={{ {{ name="Synthetic Commander" country=0 }} }}\\ncountry={{ 0={{ name="Aurora Union" type=default capital=0 government={{ authority=auth_democratic civics={{}} }} owned_planets={{}} modules={{ standard_economy_module={{ resources={{ energy=300 minerals=100 }} }} }} budget={{current_month={{income={{ planet_jobs={{ energy={energy} alloys=40 }} }} expenses={{ ships={{ energy=60 alloys=15 }} }}}}}} }} }}\\n')
os.replace(f + '.tmp', f)`, path.join(SAVES, 'aurora', name), date, String(energy))
let app, udata
async function launch() {
  const env = { ...process.env }; for (const k of Object.keys(env)) if (/^(E2E|STELLARIS_|GOOGLE_|GEMINI_|OPENAI_|NODE_ENV)/.test(k)) delete env[k]
  const t = Date.now(); app = await _electron.launch({ executablePath: EXE, env, timeout: 90000 })
  for (const s of ['stdout', 'stderr']) app.process()[s].on('data', d => log.push(String(d)))
  const page = await app.firstWindow(); udata = await app.evaluate(({ app }) => app.getPath('userData'))
  const v = await app.evaluate(({ app }) => app.getVersion()); console.log(`-- ${v} window in ${Date.now() - t}ms`)
  return [page, v]
}
const call = (p, f, ...a) => p.evaluate(([f, a]) => f.split('.').reduce((o, k) => o[k], window.electronAPI)(...a), [f, a])
async function until(name, f, ms) { const t = Date.now(); let v; while (Date.now() - t < ms) { try { v = await f() } catch (e) { v = null } if (v) return v; await sleep(700) } ok(name + ' (timed out)', false); return null }
const db = q => JSON.parse(py('import sqlite3,sys,json;c=sqlite3.connect(sys.argv[1],timeout=10);print(json.dumps(c.execute(sys.argv[2]).fetchall()))', path.join(udata, 'stellaris_history.db'), q))
const settings = () => JSON.parse(fs.readFileSync(path.join(udata, 'settings.json')))
async function keys(p, label) {
  const s = await call(p, 'getSettings')
  const raw = await app.evaluate(async ({ safeStorage }, sec) => { const o = {}; for (const [k, v] of Object.entries(sec)) { const b = Buffer.from(v, 'base64'); try { o[k] = safeStorage.decryptString(b) } catch { try { o[k] = (await safeStorage.decryptStringAsync(b)).result } catch (e) { o[k] = 'ERR ' + e.message } } } return o }, settings().secrets || {})
  for (const k in KEYS) { ok(`${label}: ${k} shown as saved`, Boolean(s[k]) && s[k].includes('...')); ok(`${label}: ${k} readable`, raw[SK[k]] === KEYS[k], raw[SK[k]] === KEYS[k] ? '' : String(raw[SK[k]]).slice(0, 60)) }
  return s
}
const installed = () => WIN ? cp.execFileSync('powershell.exe', ['-NoProfile', '-Command', `(Get-Item '${EXE}').VersionInfo.ProductVersion`]).toString().trim()
  : cp.execFileSync('defaults', ['read', path.join(EXE, '../../Info'), 'CFBundleShortVersionString']).toString().trim()
const healthy = p => until('backend healthy', async () => (await call(p, 'backend.health'))?.data?.status === 'ok', 90000)
;(async () => {
  let [p, v] = await launch(); ok('starts on 1.3.0', v === '1.3.0', v)
  await call(p, 'onboarding.complete')
  await call(p, 'saveSettings', { ...KEYS }); save('a1.sav', '2205.01.01', 200)
  await call(p, 'saveSettings', { language: 'ja', uiScale: 1.1, saveDir: SAVES, chronicleRefreshMode: 'manual' })
  await healthy(p); await until('save 1 read', () => db('select count(*) from snapshots')[0][0] >= 1, 60000)
  save('a2.sav', '2207.01.01', 320); await until('save 2 read', () => db('select count(*) from snapshots')[0][0] >= 2, 60000)
  const id = db('select save_id from sessions')[0][0]; await call(p, 'backend.setPlaythroughLabel', id, 'My label'); await sleep(1500)
  await keys(p, '1.3.0'); const b = { ev: db('select id,event_type,summary from events order by id'), sn: db('select count(*) from snapshots')[0][0], inst: settings().installId, schema: db('select version from schema_version')[0][0] }
  console.log('before', JSON.stringify(b))
  await call(p, 'saveSettings', { updateChannel: 'beta' }); await app.close(); app = null; await sleep(3000)
  // Started like a player would: no Node debugger, which would hold the app open when it quits.
  const env = { ...process.env }; for (const k of Object.keys(env)) if (/^(E2E|STELLARIS_|NODE_ENV)/.test(k)) delete env[k]
  const child = cp.spawn(EXE, ['--remote-debugging-port=9333'], { env, detached: true, stdio: ['ignore', 'pipe', 'pipe'] })
  for (const s of ['stdout', 'stderr']) child[s].on('data', d => log.push('[plain] ' + d))
  const gone = new Promise(r => child.once('exit', r))
  const target = await until('window ready', async () => (await (await fetch('http://127.0.0.1:9333/json')).json()).find(t => t.type === 'page' && /index\.html/.test(t.url)), 60000)
  const ws = new WebSocket(target.webSocketDebuggerUrl); await new Promise((r, j) => { ws.onopen = r; ws.onerror = j })
  let seq = 0; const wait = new Map(); ws.onmessage = m => { const d = JSON.parse(m.data); wait.get(d.id)?.(d.result?.result?.value) }
  const ev1 = js => new Promise(r => { wait.set(++seq, r); ws.send(JSON.stringify({ id: seq, method: 'Runtime.evaluate', params: { expression: js, awaitPromise: true, returnByValue: true } })) })
  const st = await until('update offered and downloaded', async () => { const s = await ev1('window.electronAPI.getUpdateState()'); return s?.downloaded && s }, 300000)
  console.log('update state', JSON.stringify({ v: st?.version, notes: (st?.releaseNotes || '').length })); ok('offers the beta', st?.version === TARGET, st?.version)
  ev1('window.electronAPI.installUpdate()').then(r => console.log('install', JSON.stringify(r)))
  ok('1.3.0 closes to install', await Promise.race([gone.then(() => true), sleep(90000).then(() => false)]))
  if (WIN) {
    const look = (name, keys = '') => { try { console.log(name + ': ' + cp.execFileSync('powershell.exe', ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', path.join(__dirname, 'look.ps1'), path.join(OUT, name + '.png'), ...(keys ? [keys] : [])]).toString().trim().replace(/\r?\n/g, ' ;; ')) } catch (e) { console.log(name, e.message.slice(0, 200)) } }
    await sleep(20000); look('look0'); await sleep(25000)
    // Every press of the default button that a player would need is counted.
    for (let i = 1; i <= 6 && !installed().startsWith(TARGET); i++) { look('look' + i, '{ENTER}'); await sleep(12000) }
    look('lookend'); await sleep(8000); look('lookend2', installed().startsWith(TARGET) && !cp.execSync('tasklist').toString().includes('Stellaris Companion.exe') ? '{ENTER}' : '')
  }
  await until('installed version is the beta', () => installed().startsWith(TARGET), 180000); console.log('installed', installed())
  const name = WIN ? null : 'Stellaris Companion'
  const running = () => WIN ? cp.execSync('tasklist /FI "IMAGENAME eq Stellaris Companion.exe" /NH').toString().includes('Stellaris Companion') : cp.spawnSync('pgrep', ['-x', name]).status === 0
  const re = await until('app reopens by itself', running, 90000); await sleep(12000)
  await until('database upgraded by the reopened app', () => db('select version from schema_version')[0][0] === 16, 60000)
  if (WIN) cp.spawnSync('taskkill', ['/F', '/T', '/IM', 'Stellaris Companion.exe']); else { cp.spawnSync('osascript', ['-e', 'quit app "Stellaris Companion"'], { timeout: 15000 }); await sleep(4000); cp.spawnSync('pkill', ['-x', name]) }
  await sleep(4000)
  ;[p, v] = await launch(); ok('starts on the beta', v === TARGET, v); await healthy(p); const s = await keys(p, 'beta')
  ok('settings kept', s.language === 'ja' && s.uiScale === 1.1 && s.updateChannel === 'beta' && s.saveDir === SAVES, { l: s.language, u: s.uiScale, c: s.updateChannel }); ok('install id kept', settings().installId === b.inst); ok('onboarding not repeated', await call(p, 'onboarding.getStatus') === true)
  await sleep(5000); const ev = db('select id,event_type,summary from events order by id'); ok('old events kept', JSON.stringify(ev.slice(0, b.ev.length)) === JSON.stringify(b.ev), [b.ev.length, ev.length]); console.log('events added by updating', JSON.stringify(ev.slice(b.ev.length)))
  ok('database sound', db('pragma integrity_check')[0][0] === 'ok'); ok('campaign name kept', JSON.stringify((await call(p, 'backend.playthroughs')).data).includes('My label'))
  const n = db('select count(*) from snapshots')[0][0]; save('a3.sav', '2208.01.01', 500); await until('beta reads a new save', () => db('select count(*) from snapshots')[0][0] > n, 60000)
  await p.screenshot({ path: path.join(OUT, 'beta.png') }).catch(() => {}); ok('no page error', !log.join('').includes('PAGE ERROR'))
})().catch(e => { bad++; console.log('CRASH', e) }).finally(async () => {
  fs.writeFileSync(path.join(OUT, 'app.log'), log.join('')); if (udata) fs.cpSync(path.join(udata, 'logs'), path.join(OUT, 'logs'), { recursive: true, force: true, errorOnExist: false })
  await Promise.race([app?.evaluate(({ app }) => app.exit(0)).catch(() => {}), sleep(5000)])
  console.log(bad ? `RESULT: ${bad} FAILED` : 'RESULT: ALL PASSED'); process.exit(bad ? 1 : 0)
})
