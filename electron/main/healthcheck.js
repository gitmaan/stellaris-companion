function createHealthCheckManager({
  checkBackendHealth,
  getMainWindow,
  getBackendConfigured,
  onStatusPayload,
  updateTrayMenu,
  intervalMs,
  failThreshold,
}) {
  if (typeof checkBackendHealth !== 'function') throw new Error('createHealthCheckManager: checkBackendHealth() is required')
  if (typeof getMainWindow !== 'function') throw new Error('createHealthCheckManager: getMainWindow() is required')
  if (typeof getBackendConfigured !== 'function') throw new Error('createHealthCheckManager: getBackendConfigured() is required')
  if (typeof onStatusPayload !== 'function') throw new Error('createHealthCheckManager: onStatusPayload() is required')
  if (typeof updateTrayMenu !== 'function') throw new Error('createHealthCheckManager: updateTrayMenu() is required')

  let timer = null
  let inFlight = false
  let failCount = 0
  let isQuitting = false
  let lastSentPayloadJson = null
  let lastSentWebContents = null

  function stop() {
    if (timer) {
      clearInterval(timer)
      timer = null
    }
  }

  function setIsQuitting(next) {
    isQuitting = !!next
  }

  // A direct read can observe a transient state between identical polls.
  // Deliver the next poll even when it matches the previous broadcast.
  function requestStatusReplay() {
    lastSentPayloadJson = null
  }

  function publishStatus(payload) {
    onStatusPayload(payload)

    const mainWindow = getMainWindow()
    if (!mainWindow || mainWindow.isDestroyed?.()) return

    const serialized = JSON.stringify(payload)
    if (serialized === lastSentPayloadJson && mainWindow.webContents === lastSentWebContents) {
      return
    }
    lastSentPayloadJson = serialized
    lastSentWebContents = mainWindow.webContents
    mainWindow.webContents.send('backend-status', payload)
  }

  function start() {
    stop()
    failCount = 0
    lastSentPayloadJson = null
    lastSentWebContents = null

    const perform = async () => {
      if (isQuitting || inFlight) return
      inFlight = true
      try {
        const health = await checkBackendHealth()
        failCount = 0

        const payload = {
          connected: true,
          backend_configured: getBackendConfigured(),
          ...health,
        }

        publishStatus(payload)
      } catch (e) {
        failCount++

        if (failCount >= failThreshold) {
          const payload = {
            connected: false,
            backend_configured: getBackendConfigured(),
            error: e instanceof Error ? e.message : 'Backend health check failed',
          }

          publishStatus(payload)
        }
      } finally {
        inFlight = false
        updateTrayMenu()
      }
    }

    timer = setInterval(perform, intervalMs)
    perform().catch(() => {})
  }

  return {
    start,
    stop,
    setIsQuitting,
    requestStatusReplay,
  }
}

module.exports = {
  createHealthCheckManager,
}
