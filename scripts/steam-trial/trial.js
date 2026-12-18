// Tab-local transport for the synthetic test. No prompts leave this page.
const button = document.querySelector('button')
const status = document.querySelector('[role=status]')
const entry = document.querySelector('script[data-entry]').dataset.entry
let token
let turn = 0
let receive
const state = {
  focus: 1, pinned: false, language: 'en', revision: 'trial', ack: 0,
  empire: 'Simulation · Use TEST only', date: '', question: '', answer: '', notice: '',
  draft: '', blocked: '', event: '', loading: false, retry: false,
}

async function post(route, key) {
  const headers = { 'X-Trial': '1', 'X-Turn': String(turn) }
  if (key) headers.Authorization = 'Bearer ' + key
  const result = await fetch('/' + route, { method: 'POST', credentials: 'omit', cache: 'no-store', headers })
  if (!result.ok) throw Error('Unavailable')
  return result
}
function disconnect() {
  token = null
  state.loading = false
  state.blocked = 'Disconnected. Reload to pair again.'
  receive({ ...state })
}
async function sample() {
  turn++
  state.loading = true
  state.question = state.draft
  state.answer = state.draft = state.notice = ''
  receive({ ...state })
  const reader = (await post('sample', token)).body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  for (;;) {
    const { value, done } = await reader.read()
    if (done) throw Error('Incomplete stream')
    buffer += decoder.decode(value, { stream: true })
    const lines = buffer.split('\n')
    buffer = lines.pop()
    for (const line of lines) {
      const frame = JSON.parse(line)
      if (frame.text) state.answer += frame.text
      else if (frame.status === 'complete' || frame.status === 'stopped') {
        state.loading = false
        if (frame.status === 'stopped') state.notice = 'Stopped'
      } else return disconnect()
      receive({ ...state })
      if (!state.loading) return
    }
  }
}
function action(command) {
  if (command.type === 'ready') receive({ ...state })
  if (!token) return
  if (command.type === 'edit') {
    state.ack = command.seq
    state.draft = command.text
    receive({ ...state })
  }
  if (command.type === 'send' && !state.loading && command.text === state.draft) sample().catch(disconnect)
  if (command.type === 'stop' && state.loading) post('stop', token).catch(disconnect)
  if (command.type === 'dismiss') {
    post('disconnect', token).catch(() => {})
    disconnect()
  }
}

button.onclick = async () => {
  button.disabled = true
  try {
    const { code, proof } = await (await post('pair')).json()
    status.textContent = 'Enter ' + code + ' in the trial terminal to approve this tab.'
    for (;;) {
      await new Promise(resolve => setTimeout(resolve, 750))
      const response = await post('claim', proof)
      if (response.status === 202) continue
      token = (await response.json()).token
      break
    }
    window.compactAdvisor = { subscribe: fn => { receive = fn }, action }
    await import(entry)
  } catch {
    status.textContent = 'Unavailable, denied or expired. Revoke the session in the terminal and try again.'
    button.disabled = false
  }
}
window.addEventListener('pagehide', () => {
  if (token) fetch('/disconnect', { method: 'POST', keepalive: true, credentials: 'omit',
    headers: { 'X-Trial': '1', Authorization: 'Bearer ' + token } }).catch(() => {})
  token = null
})
