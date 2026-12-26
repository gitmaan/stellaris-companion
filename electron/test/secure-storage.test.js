const assert = require('node:assert/strict')
const test = require('node:test')

const {
  createSecretStorage,
  getSecretStorageStatus,
  listStoredSecretKeys,
} = require('../main/secureStorage')

class MemoryStore {
  constructor(initial = {}) {
    this.values = new Map(Object.entries(initial))
  }

  get(key) {
    return this.values.get(key)
  }

  set(key, value) {
    this.values.set(key, value)
  }

  delete(key) {
    this.values.delete(key)
  }
}

const encode = value => Buffer.from(value).toString('base64')

// Chromium marks Linux ciphertext "v11" with a keyring and "v10" without one.
function fakeSafeStorage({ backend = 'gnome_libsecret', prefix = 'v11' } = {}) {
  return {
    isAsyncEncryptionAvailable: async () => true,
    getSelectedStorageBackend: () => backend,
    encryptStringAsync: async value => Buffer.from(`${prefix}:${value}`),
    decryptStringAsync: async (value) => {
      const text = value.toString('utf8')
      if (!/^v1[01]:/.test(text)) throw new Error('Not encrypted')
      return { result: text.slice(4), shouldReEncrypt: false }
    },
  }
}

function setup({ initial, platform = 'linux', irreplaceableKeys, ...options } = {}) {
  const store = new MemoryStore(initial)
  const safeStorage = fakeSafeStorage(options)
  const open = () => createSecretStorage({
    safeStorage, store, platform, irreplaceableKeys, listKeys: () => [...store.values.keys()],
  })
  return { store, safeStorage, open, storage: open() }
}

test('persists secrets only when the selected backend protects data at rest', async () => {
  const { store, storage, open } = setup()

  const saved = storage.setSecret('api-key', 'secret-value')
  assert.equal(storage.getSecret('api-key'), 'secret-value', 'readable before the write finishes')
  assert.deepEqual(await saved, { persisted: true })
  assert.equal(store.get('api-key'), encode('v11:secret-value'))
  assert.equal(storage.getSecret('api-key'), 'secret-value')
  assert.equal(storage.getStatus().persistentEncryptionAvailable, true)

  const restarted = open()
  await restarted.refresh()
  assert.equal(restarted.getSecret('api-key'), 'secret-value')
})

for (const [name, options] of [
  ['basic_text', { backend: 'basic_text', prefix: 'v10' }],
  ['a selected keyring that is not running', { backend: 'gnome_libsecret', prefix: 'v10' }],
]) {
  test(`keeps new secrets in memory only on Linux with ${name}`, async () => {
    const { store, storage } = setup(options)

    assert.deepEqual(await storage.setSecret('api-key', 'session-secret'), { persisted: false })
    assert.equal(store.get('api-key'), undefined)
    assert.equal(storage.getSecret('api-key'), 'session-secret')
    assert.equal(storage.getStatus().persistentEncryptionAvailable, false)
  })

  test(`moves unprotected values out of persistent storage with ${name}`, async () => {
    const { store, storage } = setup({ ...options, initial: { 'api-key': encode('v10:legacy-secret') } })

    await storage.refresh()
    assert.equal(storage.getSecret('api-key'), 'legacy-secret')
    assert.equal(store.get('api-key'), undefined)
    assert.equal(storage.getSecret('api-key'), 'legacy-secret')
  })
}

test('treats the v10 format as protected on macOS and Windows', async () => {
  for (const platform of ['darwin', 'win32']) {
    const { store, storage } = setup({ platform, prefix: 'v10' })
    assert.deepEqual(await storage.setSecret('api-key', 'value'), { persisted: true })
    assert.equal(store.get('api-key'), encode('v10:value'))
  }
})

test('reports backend and availability separately from protected storage', async () => {
  assert.deepEqual(
    await getSecretStorageStatus(fakeSafeStorage({ backend: 'basic_text', prefix: 'v10' }), 'linux'),
    { backend: 'basic_text', encryptionAvailable: true, persistentEncryptionAvailable: false },
  )
})

test('fails closed when Linux cannot identify the selected storage backend', async () => {
  const status = await getSecretStorageStatus(fakeSafeStorage({ backend: 'unknown' }), 'linux')
  assert.equal(status.persistentEncryptionAvailable, false)
})

for (const failure of ['decrypt failure', 'unavailable keychain']) {
  test(`preserves stored credentials through ${failure} and recovers on a later read`, async () => {
    const original = encode('v11:original-secret')
    const { store, storage, safeStorage } = setup({ initial: { 'api-key': original } })
    const decrypt = safeStorage.decryptStringAsync
    let locked = true
    safeStorage.isAsyncEncryptionAvailable = async () => failure !== 'unavailable keychain' || !locked
    safeStorage.decryptStringAsync = async (buffer) => {
      if (locked) throw new Error('Keychain locked')
      return decrypt(buffer)
    }

    await storage.refresh()
    assert.equal(storage.getSecret('api-key'), null)
    assert.equal(store.get('api-key'), original)
    assert.equal(storage.getStatus().decryptionFailed, true)
    locked = false
    await storage.refresh()
    assert.equal(storage.getSecret('api-key'), 'original-secret')
    assert.equal(store.get('api-key'), original)
    assert.equal(storage.getStatus().decryptionFailed, false)
  })
}

test('the latest change wins when writes overlap', async () => {
  const { store, storage, safeStorage } = setup()
  const encrypt = safeStorage.encryptStringAsync
  const release = {}
  safeStorage.encryptStringAsync = async (value) => {
    if (value === 'first') await new Promise((resolve) => { release.first = resolve })
    return encrypt(value)
  }
  const first = storage.setSecret('api-key', 'first')
  while (!release.first) await new Promise(resolve => setImmediate(resolve))
  await storage.setSecret('api-key', 'second')
  release.first()
  await first
  assert.equal(store.get('api-key'), encode('v11:second'))
  assert.equal(storage.getSecret('api-key'), 'second')

  const removed = storage.setSecret('api-key', 'third')
  storage.setSecret('api-key', null)
  await removed
  await storage.flush()
  assert.equal(store.get('api-key'), undefined)
  assert.equal(storage.getSecret('api-key'), null)
})

test('a change made while stored secrets are loading is not overwritten', async () => {
  const { storage, safeStorage } = setup({ initial: { 'api-key': encode('v11:old') } })
  const decrypt = safeStorage.decryptStringAsync
  let change
  safeStorage.decryptStringAsync = async (buffer) => {
    change ||= storage.setSecret('api-key', 'new')
    return decrypt(buffer)
  }
  await storage.refresh()
  await change
  assert.equal(storage.getSecret('api-key'), 'new')
})

test('a failed write keeps the secret for the session and does not block later writes', async () => {
  const { store, storage, safeStorage } = setup({
    platform: 'darwin',
    initial: { 'api-key': encode('v10:stale-value') },
  })
  const encrypt = safeStorage.encryptStringAsync
  let shouldFail = true
  safeStorage.encryptStringAsync = async (value) => {
    if (shouldFail) throw new Error('Keychain denied')
    return encrypt(value)
  }

  assert.deepEqual(await storage.setSecret('api-key', 'value'), { persisted: false })
  assert.equal(store.get('api-key'), undefined, 'old ciphertext is removed when replacement write fails')
  assert.equal(storage.getSecret('api-key'), 'value')
  assert.equal(storage.getStatus().persistentEncryptionAvailable, false)

  shouldFail = false
  assert.deepEqual(await storage.setSecret('other-key', 'other-value'), { persisted: true })
  assert.equal(store.get('other-key'), encode('v11:other-value'))
  assert.equal(storage.getStatus().persistentEncryptionAvailable, false, 'still unavailable while api-key is unsaved')

  assert.deepEqual(await storage.setSecret('api-key', 'recovered-value'), { persisted: true })
  assert.equal(store.get('api-key'), encode('v11:recovered-value'))
  assert.equal(storage.getSecret('api-key'), 'recovered-value')
  assert.equal(storage.getStatus().persistentEncryptionAvailable, true)
})

test('keeps valid Linux v11 ciphertext on disk when the storage probe fails transiently', async () => {
  const protectedValue = encode('v11:keyring-secret')
  const { store, storage, safeStorage } = setup({
    platform: 'linux',
    initial: { 'api-key': protectedValue },
  })
  safeStorage.encryptStringAsync = async () => { throw new Error('Transient probe error') }

  await storage.refresh()
  assert.equal(storage.getSecret('api-key'), 'keyring-secret')
  assert.equal(store.get('api-key'), protectedValue)
  assert.equal(storage.getStatus().persistentEncryptionAvailable, false)
})

test('an irreplaceable secret stays on disk until a keyring can protect it', async () => {
  const unprotected = encode('v10:publisher-key')
  const { store, safeStorage, open, storage } = setup({
    prefix: 'v10', initial: { publisher: unprotected }, irreplaceableKeys: ['publisher'],
  })

  await storage.refresh()
  assert.equal(storage.getSecret('publisher'), 'publisher-key')
  assert.equal(store.get('publisher'), unprotected)
  assert.equal(storage.getStatus().persistentEncryptionAvailable, false)

  safeStorage.encryptStringAsync = async value => Buffer.from(`v11:${value}`)
  const restarted = open()
  await restarted.refresh()
  assert.equal(restarted.getSecret('publisher'), 'publisher-key')
  assert.equal(store.get('publisher'), encode('v11:publisher-key'))
})

test('keepPrevious leaves the last saved value when a new one cannot be saved', async () => {
  const saved = encode('v11:accounts')
  const { store, storage, safeStorage, open } = setup({ initial: { accounts: saved } })
  const encrypt = safeStorage.encryptStringAsync
  safeStorage.encryptStringAsync = async () => { throw new Error('Keyring temporarily unavailable') }

  assert.deepEqual(await storage.setSecret('accounts', 'newer', { keepPrevious: true }), { persisted: false })
  assert.equal(storage.getSecret('accounts'), 'newer')
  assert.equal(store.get('accounts'), saved)

  safeStorage.encryptStringAsync = encrypt
  const restarted = open()
  await restarted.refresh()
  assert.equal(restarted.getSecret('accounts'), 'accounts')
})

test('a probe failure during write keeps status unavailable until the secret is saved or cleared', async () => {
  const { store, storage, safeStorage } = setup({ platform: 'linux' })
  const encrypt = safeStorage.encryptStringAsync
  let probeFails = true
  safeStorage.encryptStringAsync = async (value) => {
    if (probeFails && value === 'sample') throw new Error('Keyring temporarily unavailable')
    return encrypt(value)
  }

  assert.deepEqual(await storage.setSecret('api-key', 'session-only'), { persisted: false })
  assert.equal(store.get('api-key'), undefined)
  assert.equal(storage.getSecret('api-key'), 'session-only')
  assert.equal(storage.getStatus().persistentEncryptionAvailable, false)

  probeFails = false
  await storage.refresh()
  assert.equal(storage.getStatus().persistentEncryptionAvailable, false)

  await storage.setSecret('api-key', null)
  assert.equal(storage.getStatus().persistentEncryptionAvailable, true)
})

test('flush waits for writes that start while earlier writes are finishing', async () => {
  const { store, storage, safeStorage } = setup({ platform: 'darwin' })
  const encrypt = safeStorage.encryptStringAsync
  let releaseFirst
  let releaseSecond
  let secondStarted = false
  safeStorage.encryptStringAsync = async (value) => {
    if (value === 'first') {
      await new Promise((resolve) => { releaseFirst = resolve })
    } else if (value === 'second') {
      secondStarted = true
      await new Promise((resolve) => { releaseSecond = resolve })
    }
    return encrypt(value)
  }

  const first = storage.setSecret('key-1', 'first')
  while (!releaseFirst) await new Promise(resolve => setImmediate(resolve))

  const flushed = storage.flush()
  let flushResolved = false
  flushed.then(() => { flushResolved = true })

  const second = storage.setSecret('key-2', 'second')
  while (!releaseSecond) await new Promise(resolve => setImmediate(resolve))

  releaseFirst()
  await first
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(secondStarted, true)
  assert.equal(flushResolved, false)

  releaseSecond()
  await flushed
  await second
  assert.equal(flushResolved, true)
  assert.equal(store.get('key-1'), encode('v11:first'))
  assert.equal(store.get('key-2'), encode('v11:second'))
})

test('re-encrypts after a key rotation and keeps the original if that fails', async () => {
  for (const fails of [false, true]) {
    const original = encode('v11:value')
    const { store, storage, safeStorage } = setup({ platform: 'darwin', initial: { 'api-key': original } })
    safeStorage.decryptStringAsync = async () => ({ result: 'value', shouldReEncrypt: true })
    safeStorage.encryptStringAsync = async () => {
      if (fails) throw new Error('Keychain denied')
      return Buffer.from('rotated')
    }
    await storage.refresh()
    assert.equal(store.get('api-key'), fails ? original : encode('rotated'))
    assert.equal(storage.getSecret('api-key'), 'value')
  }
})

test('finds every kind of stored secret', () => {
  assert.deepEqual(listStoredSecretKeys({ store: {
    secrets: { 'google-api-key': 'a', 'chatgpt-accounts': 'b' },
    'reportSaveToken-1': 'c', 'saveDonationToken-2': 'd', reportSaves: [], language: 'en',
  } }), ['secrets.google-api-key', 'secrets.chatgpt-accounts', 'reportSaveToken-1', 'saveDonationToken-2'])
  assert.deepEqual(listStoredSecretKeys({ store: {} }), [])
})
