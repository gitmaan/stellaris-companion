// Isolated Steam browser compatibility test. No Companion API, provider, save or filesystem access.
// Run with Node 22+ on the gaming PC. Stop with Ctrl+C. Expires automatically.
const http = require('node:http')
const crypto = require('node:crypto')
const { once } = require('node:events')
const nonce = crypto.randomBytes(18).toString('base64')
const page = `<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Advisor | Steam browser check</title>
<style nonce="${nonce}">body{max-width:36em;margin:auto;padding:18px;background:#08131c;color:#dfeef6;font:16px/1.5 system-ui}h1{font-size:20px;color:#87e6f2}p{margin:8px 0}input,button{padding:10px;background:#102c3b;border:1px solid #388594;color:white;border-radius:4px;font:inherit;max-width:100%;box-sizing:border-box}button{cursor:pointer}output{display:block;min-height:56px;color:#91edd4;margin-top:10px}small{color:#a5bbc6}</style>
<h1>Advisor · Steam browser check</h1>
<p>1. Type TEST to check keyboard focus. The text stays in this tab.</p>
<input aria-label="Type TEST" maxlength="4" placeholder="TEST" autocomplete="off" spellcheck="false">
<p>2. Run the check. Pin this browser and return to the game. Watch for three updates.</p>
<button>Run check</button>
<output aria-live="polite">Ready</output>
<p>3. Reopen the overlay. Is TEST still here? Does the final update appear?</p>
<small>Simulated messages only. No access to Companion, game files or AI. Reload starts over.</small>
<script nonce="${nonce}">
const out=document.querySelector('output'),button=document.querySelector('button')
button.onclick=async()=>{
 button.disabled=true
 const began=performance.now();out.textContent='Connecting…'
 try{
  const res=await fetch('/sample',{method:'POST',headers:{'Content-Type':'application/json','X-Advisor-Fixture':'1'},body:'{}',cache:'no-store',credentials:'omit'})
  if(!res.ok||!res.body)throw Error('No stream')
  const reader=res.body.getReader(),decoder=new TextDecoder()
  let pending='',times=[]
  for(;;){
   const {value,done}=await reader.read()
   if(done)break
   pending+=decoder.decode(value,{stream:true})
   const lines=pending.split('\\n')
   pending=lines.pop()
   for(const line of lines){
    const step=JSON.parse(line).step
    if(step!==times.length+1)throw Error('Wrong order')
    times.push(((performance.now()-began)/1000).toFixed(1)+'s')
    out.textContent=step+' of 3 · '+times.join(' / ')
   }
  }
  if(times.length!==3)throw Error('Incomplete')
 }catch{out.textContent='No complete stream. Reopen the page and try again.'}
 finally{button.disabled=false}
}
</script></html>`
async function start() {
  let origin
  let busy = false
  const server = http.createServer((req, res) => {
    res.setHeader('Cache-Control', 'no-store')
    res.setHeader(
      'Content-Security-Policy',
      "default-src 'none'; script-src 'nonce-" +
        nonce +
        "'; style-src 'nonce-" +
        nonce +
        "'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    )
    res.setHeader('X-Content-Type-Options', 'nosniff')
    res.setHeader('Referrer-Policy', 'no-referrer')
    const deny = (code = 403) => {
      res.writeHead(code)
      res.end()
    }
    if ('http://' + req.headers.host !== origin) return deny()
    if (req.url === '/' && req.method === 'GET') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' })
      res.end(page)
      return
    }
    if (req.url !== '/sample' || req.method !== 'POST') return deny(404)
    if (
      req.headers.origin !== origin ||
      req.headers['x-advisor-fixture'] !== '1' ||
      req.headers['content-type'] !== 'application/json' ||
      req.headers['content-length'] !== '2'
    )
      return deny()
    if (busy) return deny(429)
    busy = true
    res.writeHead(200, { 'Content-Type': 'application/x-ndjson; charset=utf-8' })
    const emit = (n) => res.write(JSON.stringify({ step: n }) + '\n')
    emit(1)
    const tick = setTimeout(() => emit(2), 3000)
    const last = setTimeout(() => {
      emit(3)
      res.end()
    }, 6000)
    res.on('close', () => {
      clearTimeout(tick)
      clearTimeout(last)
      busy = false
    })
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  origin = 'http://127.0.0.1:' + server.address().port
  const close = () => {
    server.close()
    server.closeAllConnections()
  }
  setTimeout(close, 10 * 60 * 1000).unref()
  return { origin, close }
}
module.exports = { start }
if (require.main === module)
  start().then(({ origin }) =>
    console.log(
      'Open this address in the Steam overlay browser on this computer: ' +
        origin +
        '/\nExpires in 10 minutes. Ctrl+C to stop.',
    ),
  )
