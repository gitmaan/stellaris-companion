const DEFAULT_WINDOW_BOUNDS = {
  width: 1000,
  height: 700,
  minWidth: 420,
  minHeight: 500,
}

function rectsIntersectWithMargin(rect, area, minOverlapX, minOverlapY) {
  if (!area || !Number.isFinite(area.x) || !Number.isFinite(area.y)
      || !Number.isFinite(area.width) || !Number.isFinite(area.height)) {
    return false
  }
  const overlapX = Math.min(rect.x + rect.width, area.x + area.width) - Math.max(rect.x, area.x)
  const overlapY = Math.min(rect.y + rect.height, area.y + area.height) - Math.max(rect.y, area.y)
  return overlapX >= minOverlapX && overlapY >= minOverlapY
}

function sanitizeWindowBounds(windowState, displays = [], defaults = DEFAULT_WINDOW_BOUNDS) {
  const minWidth = defaults.minWidth ?? DEFAULT_WINDOW_BOUNDS.minWidth
  const minHeight = defaults.minHeight ?? DEFAULT_WINDOW_BOUNDS.minHeight
  const fallbackWidth = defaults.width ?? DEFAULT_WINDOW_BOUNDS.width
  const fallbackHeight = defaults.height ?? DEFAULT_WINDOW_BOUNDS.height

  const rawWidth = Number(windowState?.width)
  const rawHeight = Number(windowState?.height)
  const width = Number.isFinite(rawWidth) && rawWidth >= minWidth ? Math.round(rawWidth) : fallbackWidth
  const height = Number.isFinite(rawHeight) && rawHeight >= minHeight ? Math.round(rawHeight) : fallbackHeight

  const rawX = windowState?.x
  const rawY = windowState?.y
  const hasPosition = typeof rawX === 'number' && Number.isFinite(rawX)
    && typeof rawY === 'number' && Number.isFinite(rawY)

  if (!hasPosition || !Array.isArray(displays) || displays.length === 0) {
    return { width, height, x: undefined, y: undefined }
  }

  const candidate = { x: Math.round(rawX), y: Math.round(rawY), width, height }
  const minOverlapX = Math.min(width, 100)
  const minOverlapY = Math.min(height, 50)
  const visibleOnAnyDisplay = displays.some((display) => {
    const area = display?.workArea || display?.bounds
    return rectsIntersectWithMargin(candidate, area, minOverlapX, minOverlapY)
  })

  if (!visibleOnAnyDisplay) {
    return { width, height, x: undefined, y: undefined }
  }

  return candidate
}

// Only move a live window when it is stranded, for example after an unplug.
// Positioning is in display-independent coordinates, including negative origins.
function recoverWindowBounds(bounds, displays, primary) {
  if (!displays?.length || sanitizeWindowBounds(bounds, displays).x !== undefined) return null
  const area = primary?.workArea || displays[0]?.workArea || displays[0]?.bounds
  if (!area || !Number.isFinite(area.width) || !Number.isFinite(area.height)) return null
  const width = Math.max(DEFAULT_WINDOW_BOUNDS.minWidth, Math.min(bounds.width, area.width))
  const height = Math.max(DEFAULT_WINDOW_BOUNDS.minHeight, Math.min(bounds.height, area.height))
  return {
    width, height,
    x: area.x + Math.max(0, Math.floor((area.width - width) / 2)),
    y: area.y + Math.max(0, Math.floor((area.height - height) / 2)),
  }
}

module.exports = {
  recoverWindowBounds,
  DEFAULT_WINDOW_BOUNDS,
  sanitizeWindowBounds,
}
