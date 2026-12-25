// Ingestion stages that end on their own, usually within a few seconds.
const LOADING_STAGES = new Set(['waiting_for_stable_save', 'parsing_t0', 'precomputing_t2', 'persisting'])

function createHealthCheckManager({
  checkBackendHealth,
  getMainWindow,
  getBackendConfigured,
  onStatusPayload,
  updateTrayMenu,
  intervalMs,
  // Used while a save is loading, so the new briefing shows as soon as it is ready.
  loadingIntervalMs = intervalMs,
  failThreshold,
}) {
  if (typeof checkBackendHealth !== 'function') throw new Error('createHealthCheckManager: checkBackendHealth() is required')
  if (typeof getMainWindow !== 'function') throw new Error('createHealthCheckManager: getMainWindow() is required')
  if (typeof getBackendConfigured !== 'function') throw new Error('createHealthCheckManager: getBackendConfigured() is required')
  if (typeof onStatusPayload !== 'function') throw new Error('createHealthCheckManager: onStatusPayload() is required')
  if (typeof updateTrayMenu !== 'function') throw new Error('createHealthCheckManager: updateTrayMenu() is required')

  let timer = null
  // Changes on every start and stop, so a check that outlives its run is dropped.
  let run = 0
  let checking = false
  // Set when a check is asked for while one is running, which may have read an older state.
  let checkAgain = false
  let perform = null
  let failCount = 0
  let isQuitting = false
  let lastSentPayloadJson = null
  let lastSentWebContents = null

  function stop() {
    run++
    perform = null
    checking = false
    checkAgain = false
    if (timer) {
      clearTimeout(timer)
      timer = null
    }
  }

  function setIsQuitting(next) {
    isQuitting = !!next
  }

  // Check without waiting for the next poll. Does nothing while stopped.
  function checkNow() {
    if (checking) {
      checkAgain = true
    } else if (perform) {
      clearTimeout(timer)
      perform()
    }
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

    const currentRun = run
    const scheduleNext = (delayMs) => {
      if (currentRun === run) timer = setTimeout(perform, delayMs)
    }

    perform = async () => {
      if (isQuitting) {
        // Quitting can be called off, so keep the timer going without a check.
        scheduleNext(intervalMs)
        return
      }
      let nextCheckMs = intervalMs
      checking = true
      try {
        const health = await checkBackendHealth()
        if (currentRun !== run) return
        failCount = 0
        if (LOADING_STAGES.has(health?.ingestion?.stage)) {
          nextCheckMs = Math.min(intervalMs, loadingIntervalMs)
        }

        const payload = {
          connected: true,
          backend_configured: getBackendConfigured(),
          ...health,
        }

        publishStatus(payload)
      } catch (e) {
        if (currentRun !== run) return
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
        if (currentRun === run) {
          checking = false
          scheduleNext(checkAgain ? 0 : nextCheckMs)
          checkAgain = false
        }
        updateTrayMenu()
      }
    }

    perform().catch(() => {})
  }

  return {
    start,
    stop,
    checkNow,
    setIsQuitting,
    requestStatusReplay,
  }
}

module.exports = {
  createHealthCheckManager,
}
