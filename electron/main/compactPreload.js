// This window can present a conversation and request a few actions. It never
// receives the application's general preload, settings or backend credentials.
const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('compactAdvisor', {
  subscribe(receive) {
    const listener = (_event, state) => receive(state)
    ipcRenderer.on('compact:view', listener)
    return () => ipcRenderer.removeListener('compact:view', listener)
  },
  action: action => ipcRenderer.send('compact:action', action),
})
