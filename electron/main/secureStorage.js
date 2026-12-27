// Chromium encrypts with a fixed, public key when Linux has no usable keyring,
// even if a keyring backend was selected, and marks that ciphertext "v10".
// On macOS and Windows "v10" is the normal, protected format.
const LINUX_UNPROTECTED_PREFIX = 'v10'

async function getSecretStorageStatus(safeStorage, platform = process.platform) {
  let encryptionAvailable = false
  try {
    encryptionAvailable = Boolean(await safeStorage?.isAsyncEncryptionAvailable?.())
  } catch {
    encryptionAvailable = false
  }
  if (platform !== 'linux') {
    return { backend: null, encryptionAvailable, persistentEncryptionAvailable: encryptionAvailable }
  }

  let backend = null
  try {
    backend = safeStorage?.getSelectedStorageBackend?.() ?? null
  } catch {
    backend = null
  }
  let isProtected = encryptionAvailable && Boolean(backend) && !['basic_text', 'unknown'].includes(backend)
  if (isProtected) {
    try {
      const sample = await safeStorage.encryptStringAsync('sample')
      isProtected = sample.subarray(0, 3).toString() !== LINUX_UNPROTECTED_PREFIX
    } catch {
      isProtected = false
    }
  }
  return { backend, encryptionAvailable, persistentEncryptionAvailable: isProtected }
}

function listStoredSecretKeys(store) {
  const settings = store.store
  return [
    ...Object.keys(settings.secrets || {}).map(key => `secrets.${key}`),
    ...Object.keys(settings).filter(key => /^(reportSave|saveDonation)Token-/.test(key)),
  ]
}

/**
 * Encryption is asynchronous, but secrets are read synchronously all over the
 * main process. refresh() decrypts what is stored into memory, getSecret()
 * reads that copy, and setSecret() updates it at once and encrypts to disk.
 */
function createSecretStorage({
  safeStorage,
  store,
  listKeys = () => listStoredSecretKeys(store),
  // Secrets nothing can replace. An unprotected copy stays on disk until it can be protected.
  irreplaceableKeys = [],
  platform = process.platform,
}) {
  // Values with no current ciphertext on disk: session-only or still being written.
  const sessionSecrets = new Map()
  // Values read from disk, valid only while the stored ciphertext is unchanged.
  const decryptedSecrets = new Map()
  const unreadableSecrets = new Set()
  const latestWrite = new Map()
  const pendingWrites = new Set()
  // Secrets whose latest value could not be saved. They last until the app closes.
  const unsavedSecrets = new Set()
  let refreshing = null
  let status = { backend: null, encryptionAvailable: false, persistentEncryptionAvailable: false }

  function getStatus() {
    return {
      ...status,
      persistentEncryptionAvailable: status.persistentEncryptionAvailable && unsavedSecrets.size === 0,
      decryptionFailed: unreadableSecrets.size > 0,
    }
  }

  function isUnprotected(stored) {
    return platform === 'linux'
      && Buffer.from(stored, 'base64').subarray(0, 3).toString() === LINUX_UNPROTECTED_PREFIX
  }

  async function readStored(key) {
    if (sessionSecrets.has(key)) return
    const stored = store.get(key)
    if (!stored) return
    if (decryptedSecrets.get(key)?.stored === stored) return

    let value
    let shouldReEncrypt = false
    let failed = false
    try {
      if (!status.encryptionAvailable) throw new Error('Credential storage unavailable')
      ;({ result: value, shouldReEncrypt } = await safeStorage.decryptStringAsync(Buffer.from(stored, 'base64')))
    } catch {
      failed = true
    }
    // The secret was replaced or removed while it was being decrypted.
    if (sessionSecrets.has(key) || store.get(key) !== stored) return
    if (failed) {
      // A failed decrypt cannot distinguish ciphertext from old base64 plaintext.
      // Preserve the original so a temporarily unavailable keychain can recover.
      unreadableSecrets.add(key)
      return
    }
    unreadableSecrets.delete(key)
    // Only the ciphertext itself shows that it is unprotected. A failed status
    // check must not remove a secret the keyring protects.
    const unprotected = isUnprotected(stored)
    if (!status.persistentEncryptionAvailable && unprotected && !irreplaceableKeys.includes(key)) {
      if (value) sessionSecrets.set(key, value)
      store.delete(key)
      return
    }
    decryptedSecrets.set(key, { stored, value })
    if ((shouldReEncrypt || unprotected) && status.persistentEncryptionAvailable) await reEncrypt(key, stored, value)
  }

  // Move a secret to the current OS key, keeping the readable original on failure.
  async function reEncrypt(key, stored, value) {
    try {
      const encrypted = (await safeStorage.encryptStringAsync(value)).toString('base64')
      if (sessionSecrets.has(key) || store.get(key) !== stored) return
      store.set(key, encrypted)
      decryptedSecrets.set(key, { stored: encrypted, value })
    } catch { /* The next refresh after a restart tries again. */ }
  }

  async function refreshOnce() {
    status = await getSecretStorageStatus(safeStorage, platform)
    const keys = listKeys()
    for (const key of unreadableSecrets) {
      if (!store.get(key)) unreadableSecrets.delete(key)
    }
    for (const key of keys) await readStored(key)
  }

  function refresh() {
    refreshing ||= refreshOnce().finally(() => { refreshing = null })
    return refreshing
  }

  function getSecret(key) {
    if (sessionSecrets.has(key)) return sessionSecrets.get(key)
    const stored = store.get(key)
    if (!stored) return null
    const decrypted = decryptedSecrets.get(key)
    return decrypted?.stored === stored ? decrypted.value : null
  }

  async function writeSecret(key, value, write, keepPrevious) {
    const superseded = () => latestWrite.get(key) !== write
    const notSaved = () => {
      unsavedSecrets.add(key)
      try {
        if (!keepPrevious) store.delete(key)
      } catch { /* A full disk: the old value stays until the next successful save. */ }
      return { persisted: false }
    }
    try {
      status = await getSecretStorageStatus(safeStorage, platform)
      if (superseded()) return { persisted: false }
      if (!status.persistentEncryptionAvailable) return notSaved()
      const encrypted = (await safeStorage.encryptStringAsync(value)).toString('base64')
      if (superseded()) return { persisted: false }
      store.set(key, encrypted)
      decryptedSecrets.set(key, { stored: encrypted, value })
      sessionSecrets.delete(key)
      unsavedSecrets.delete(key)
      return { persisted: true }
    } catch {
      if (superseded()) return { persisted: false }
      return notSaved()
    }
  }

  // Resolves once the secret is on disk, or is known to be session-only.
  // keepPrevious leaves the last saved value on disk when the new one cannot be saved.
  function setSecret(key, value, { keepPrevious = false } = {}) {
    const write = Symbol(key)
    latestWrite.set(key, write)
    unreadableSecrets.delete(key)
    decryptedSecrets.delete(key)
    if (!value) {
      sessionSecrets.delete(key)
      unsavedSecrets.delete(key)
      store.delete(key)
      return Promise.resolve({ persisted: false })
    }
    sessionSecrets.set(key, value)
    const pending = writeSecret(key, value, write, keepPrevious).finally(() => pendingWrites.delete(pending))
    pendingWrites.add(pending)
    return pending
  }

  async function flush() {
    // A write can start while earlier ones finish.
    while (pendingWrites.size > 0) await Promise.allSettled([...pendingWrites])
  }

  return {
    flush,
    getSecret,
    getStatus,
    refresh,
    setSecret,
  }
}

module.exports = {
  createSecretStorage,
  getSecretStorageStatus,
  listStoredSecretKeys,
}
