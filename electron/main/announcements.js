const semver = require('semver')
const { getAnnouncementReadIds } = require('./announcementsState')

const DEFAULT_ANNOUNCEMENTS_URL = 'https://raw.githubusercontent.com/gitmaan/stellaris-companion/main/announcements.json'
const DEFAULT_FETCH_INTERVAL_MS = 1800000 // 30 minutes
const IS_E2E = process.env.E2E === '1'

/**
 * Compare two semver strings (e.g. "1.2.3" vs "1.3.0-beta.1").
 * @param {string} a - First version
 * @param {string} b - Second version
 * @returns {number|null} -1 if a < b, 0 if equal, 1 if a > b, or null if invalid
 */
function compareSemver(a, b) {
  const va = semver.valid(a) || semver.coerce(a)?.version
  const vb = semver.valid(b) || semver.coerce(b)?.version
  if (!va || !vb) return null
  return semver.compare(va, vb)
}

/**
 * Filter announcements by date range and app version.
 * @param {Object} data - Parsed announcements JSON
 * @param {string} appVersion - Current app version (semver)
 * @returns {Array} Filtered announcements
 */
function filterAnnouncements(data, appVersion) {
  if (!data || !Array.isArray(data.announcements)) return []
  const now = new Date()
  return data.announcements.filter((a) => {
    if (!a.publishedAt || new Date(a.publishedAt) > now) return false
    if (a.expiresAt && new Date(a.expiresAt) <= now) return false
    if (a.minVersion) {
      const cmp = compareSemver(appVersion, a.minVersion)
      if (cmp === null || cmp < 0) return false
    }
    if (a.maxVersion) {
      const cmp = compareSemver(appVersion, a.maxVersion)
      if (cmp === null || cmp > 0) return false
    }
    return true
  })
}

function createAnnouncementsService({ app, store, url = DEFAULT_ANNOUNCEMENTS_URL, fetchIntervalMs = DEFAULT_FETCH_INTERVAL_MS }) {
  let pollTimer = null
  let fetchInFlight = null

  // Migrate before startup refresh can replace the cache used by legacy read state.
  getAnnouncementReadIds(store)

  async function fetchAnnouncements(forceRefresh = false) {
    if (IS_E2E) {
      try {
        return filterAnnouncements(JSON.parse(process.env.E2E_ANNOUNCEMENTS_FIXTURE || '{}'), app.getVersion())
      } catch {
        return []
      }
    }
    const appVersion = app.getVersion()
    const cached = store.get('announcementsCache')

    if (fetchInFlight) return fetchInFlight

    if (!forceRefresh && cached && cached.fetchedAt && (Date.now() - cached.fetchedAt < fetchIntervalMs)) {
      return filterAnnouncements(cached.data, appVersion)
    }

    fetchInFlight = fetchLatestAnnouncements(appVersion, cached).finally(() => {
      fetchInFlight = null
    })
    return fetchInFlight
  }

  async function fetchLatestAnnouncements(appVersion, cached) {
    const controller = new AbortController()
    const timeout = setTimeout(() => controller.abort(), 10000)
    try {
      const response = await fetch(url, { signal: controller.signal })

      if (!response.ok) {
        console.error(`Announcements: fetch failed with HTTP ${response.status}`)
        return cached ? filterAnnouncements(cached.data, appVersion) : []
      }

      const data = await response.json()

      // Validate schema version (keep behavior aligned with prior inline implementation)
      if (!data || typeof data.version !== 'number' || data.version > 1) {
        console.log(`Announcements: unknown schema version ${data?.version}, ignoring`)
        return cached ? filterAnnouncements(cached.data, appVersion) : []
      }

      store.set('announcementsCache', { fetchedAt: Date.now(), data })
      console.log(`Announcements: fetched ${data.announcements?.length || 0} announcements`)
      return filterAnnouncements(data, appVersion)
    } catch (e) {
      if (e instanceof Error && e.name === 'AbortError') {
        console.error('Announcements: fetch timed out')
      } else {
        console.error('Announcements: fetch error:', e instanceof Error ? e.message : String(e))
      }
      return cached ? filterAnnouncements(cached.data, appVersion) : []
    } finally {
      clearTimeout(timeout)
    }
  }

  function startPolling({ onAnnouncements }) {
    if (IS_E2E) return
    if (pollTimer) clearInterval(pollTimer)

    pollTimer = setInterval(() => {
      fetchAnnouncements().then((announcements) => onAnnouncements(announcements)).catch(() => {})
    }, fetchIntervalMs)
  }

  function stopPolling() {
    if (pollTimer) {
      clearInterval(pollTimer)
      pollTimer = null
    }
  }

  return {
    fetchAnnouncements,
    startPolling,
    stopPolling,
  }
}

module.exports = {
  compareSemver,
  createAnnouncementsService,
  filterAnnouncements,
}
