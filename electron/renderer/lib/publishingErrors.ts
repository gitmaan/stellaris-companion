import type { TFunction } from 'i18next'

const errorKeys: Record<string, string> = {
  network_error: 'offline',
  timeout: 'offline',
  revision_conflict: 'conflict',
  secure_storage_unavailable: 'secureStorage',
}

/** The main process reports publishing errors in English, with a stable code. */
export function publishingErrorText(error: { code?: string; message: string }, t: TFunction): string {
  const key = error.code ? errorKeys[error.code] : undefined
  return key ? String(t(`chronicle.publish.errors.${key}`)) : error.message
}
