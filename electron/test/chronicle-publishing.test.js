const assert = require('node:assert/strict')
const test = require('node:test')
const {
  ChroniclePublishingError,
  createChroniclePublishingService,
  normalizePublicationPayload,
  registerChroniclePublishingIpcHandlers,
} = require('../main/ipc/chroniclePublishing')

class MemoryStore {
  constructor(initial = {}) {
    this.values = new Map(Object.entries(initial))
  }

  get(key, fallback) {
    return this.values.has(key) ? this.values.get(key) : fallback
  }

  set(key, value) {
    this.values.set(key, value)
  }
}

function samplePublication(overrides = {}) {
  return {
    saveId: 'save-local-only-1',
    title: 'The Test Chronicle',
    empireName: 'Test Directorate',
    language: 'en',
    visibility: 'unlisted',
    document: {
      chapters: [{
        number: 1,
        title: 'First Light',
        start_date: '2200.01.01',
        end_date: '2202.03.04',
        narrative: 'The Directorate crossed the heliopause.',
        summary: 'The first survey began.',
        is_finalized: true,
        context_stale: false,
        can_regenerate: false,
        sections: [{ type: 'prose', text: 'A quiet star witnessed the beginning.', attribution: '' }],
      }],
      current_era: null,
    },
    ...overrides,
  }
}

function createHarness(fetchImpl, extraOptions = {}) {
  const store = new MemoryStore()
  const secrets = new Map()
  const service = createChroniclePublishingService({
    store,
    getSecret: key => secrets.get(key) || null,
    setSecret: async (key, value) => {
      if (value) secrets.set(key, value)
      else secrets.delete(key)
      return { persisted: Boolean(value) }
    },
    secretStoreKey: 'chronicle-secret',
    isEncryptionAvailable: () => true,
    fetchImpl,
    apiBaseUrl: 'https://example.test/api/chronicles',
    ...extraOptions,
  })
  return { service, store, secrets }
}

function receiptResponse(revision = 1) {
  return {
    story_id: '00cd337e-0852-45bb-a15f-9b645f8db2bd',
    public_url: 'https://galacticfilingcabinet.com/chronicles/00cd337e-0852-45bb-a15f-9b645f8db2bd',
    revision,
    visibility: 'unlisted',
    moderation_status: 'not_required',
    published_at: '2026-07-21T00:00:00.000Z',
    updated_at: `2026-07-21T00:0${revision}:00.000Z`,
  }
}

test('normalizes only the structured Chronicle fields and drops local-only data', () => {
  const normalized = normalizePublicationPayload({
    ...samplePublication(),
    savePath: '/private/game.sav',
    model: 'private-model-name',
    prompt: 'private prompt',
  })

  assert.equal(normalized.saveId, 'save-local-only-1')
  assert.equal('savePath' in normalized, false)
  assert.equal('model' in normalized, false)
  assert.equal('prompt' in normalized, false)
  assert.equal('current_era' in normalized.document, false)
  assert.equal('attribution' in normalized.document.chapters[0].sections[0], false)
})

test('does not replace an established publisher identity when its secret is unreadable', async () => {
  const { service, store, secrets } = createHarness(() => {
    throw new Error('No network request expected')
  })
  const publisherId = '84b66f39-ccab-4d60-8d50-82b34537cb5d'
  store.set('chroniclePublisherId', publisherId)
  store.set('chronicle-secret', 'original-encrypted-bytes')
  await assert.rejects(service.ensurePublisherIdentity(), {
    code: 'secure_storage_unavailable',
  })
  assert.equal(store.get('chroniclePublisherId'), publisherId)
  assert.equal(store.get('chronicle-secret'), 'original-encrypted-bytes')
  assert.equal(secrets.size, 0)
})

test('does not publish or store a publisher ID when secret persistence fails, and succeeds on retry', async () => {
  let requests = 0
  let shouldPersist = false
  const store = new MemoryStore()
  const secrets = new Map()
  const service = createChroniclePublishingService({
    store,
    getSecret: key => secrets.get(key) || null,
    setSecret: async (key, value) => {
      if (!value) {
        secrets.delete(key)
        return { persisted: false }
      }
      secrets.set(key, value)
      return { persisted: shouldPersist }
    },
    secretStoreKey: 'chronicle-secret',
    isEncryptionAvailable: () => true,
    fetchImpl: async () => {
      requests += 1
      return Response.json(receiptResponse(1), { status: 201 })
    },
    apiBaseUrl: 'https://example.test/api/chronicles',
  })

  await assert.rejects(service.publish(samplePublication()), (error) => (
    error instanceof ChroniclePublishingError && error.code === 'secure_storage_unavailable'
  ))
  assert.equal(requests, 0)
  assert.equal(store.get('chroniclePublisherId'), undefined)
  assert.equal(store.get('chroniclePublications'), undefined)
  assert.equal(secrets.size, 0)

  shouldPersist = true
  const receipt = await service.publish(samplePublication())
  assert.equal(requests, 1)
  assert.equal(receipt.revision, 1)
  assert.match(store.get('chroniclePublisherId'), /^[0-9a-f-]{36}$/)
  assert.match(secrets.get('chronicle-secret'), /^[A-Za-z0-9_-]{43}$/)
})

test('concurrent identity lookups share one in-flight identity creation', async () => {
  let setSecretCalls = 0
  let releaseSave
  const store = new MemoryStore()
  const secrets = new Map()
  const service = createChroniclePublishingService({
    store,
    getSecret: key => secrets.get(key) || null,
    setSecret: async (key, value) => {
      setSecretCalls += 1
      await new Promise((resolve) => { releaseSave = resolve })
      if (value) secrets.set(key, value)
      else secrets.delete(key)
      return { persisted: Boolean(value) }
    },
    secretStoreKey: 'chronicle-secret',
    isEncryptionAvailable: () => true,
    fetchImpl: async () => Response.json(receiptResponse(1), { status: 201 }),
    apiBaseUrl: 'https://example.test/api/chronicles',
  })

  const first = service.ensurePublisherIdentity()
  const second = service.ensurePublisherIdentity()
  while (!releaseSave) await new Promise(resolve => setImmediate(resolve))
  releaseSave()

  const [id1, id2] = await Promise.all([first, second])
  assert.equal(setSecretCalls, 1)
  assert.deepEqual(id1, id2)
  assert.equal(store.get('chroniclePublisherId'), id1.publisherId)
  assert.equal(secrets.get('chronicle-secret'), id1.publisherSecret)
})

test('recovers an orphaned publisher ID when no ciphertext or published story exists', async () => {
  const { service, store, secrets } = createHarness(async () => Response.json(receiptResponse(1), { status: 201 }))
  const orphanedId = '84b66f39-ccab-4d60-8d50-82b34537cb5d'
  store.set('chroniclePublisherId', orphanedId)
  store.set('chroniclePublications', [{
    saveId: 'save-local-only-1',
    clientPublicationId: 'f47ac10b-58cc-4372-a567-0e02b2c3d479',
    state: 'failed',
    title: 'Unconfirmed Chronicle',
  }])

  const identity = await service.ensurePublisherIdentity()
  assert.notEqual(identity.publisherId, orphanedId)
  assert.equal(store.get('chroniclePublisherId'), identity.publisherId)
  assert.equal(secrets.get('chronicle-secret'), identity.publisherSecret)
  assert.deepEqual(store.get('chroniclePublications'), [])
})

test('refuses to replace a publisher ID that has a published story even without stored ciphertext', async () => {
  const { service, store, secrets } = createHarness(() => {
    throw new Error('No network request expected')
  })
  const publisherId = '84b66f39-ccab-4d60-8d50-82b34537cb5d'
  store.set('chroniclePublisherId', publisherId)
  store.set('chroniclePublications', [{
    saveId: 'save-local-only-1',
    clientPublicationId: 'f47ac10b-58cc-4372-a567-0e02b2c3d479',
    storyId: '00cd337e-0852-45bb-a15f-9b645f8db2bd',
    revision: 1,
    state: 'published',
    title: 'Published Chronicle',
  }])

  await assert.rejects(service.ensurePublisherIdentity(), {
    code: 'secure_storage_unavailable',
  })
  assert.equal(store.get('chroniclePublisherId'), publisherId)
  assert.equal(secrets.size, 0)
  assert.equal(store.get('chroniclePublications').length, 1)
})

test('publishes, updates, checks status, and deletes with an encrypted anonymous identity', async () => {
  const requests = []
  const { service, store, secrets } = createHarness(async (url, init) => {
    requests.push({ url, init, body: init.body ? JSON.parse(init.body) : null })
    const revision = init.method === 'PUT' ? 2 : 1
    if (init.method === 'DELETE') return new Response(null, { status: 204 })
    return Response.json(receiptResponse(revision), { status: init.method === 'POST' ? 201 : 200 })
  })

  const created = await service.publish(samplePublication())
  assert.equal(created.revision, 1)
  assert.match(store.get('chroniclePublisherId'), /^[0-9a-f-]{36}$/)
  assert.match(secrets.get('chronicle-secret'), /^[A-Za-z0-9_-]{43}$/)
  assert.equal(requests[0].init.method, 'POST')
  assert.equal(requests[0].init.redirect, 'error')
  assert.equal('saveId' in requests[0].body, false)
  assert.equal(requests[0].body.client_publication_id, created.clientPublicationId)

  const updated = await service.publish(samplePublication({ title: 'The Test Chronicle, Revised' }))
  assert.equal(updated.revision, 2)
  assert.equal(updated.title, 'The Test Chronicle, Revised')
  assert.equal(requests[1].init.method, 'PUT')
  assert.equal(requests[1].body.expected_revision, 1)

  const status = await service.getStatus('save-local-only-1')
  assert.equal(status.state, 'published')
  assert.equal(status.receipt.revision, 1)
  assert.equal(requests[2].init.method, 'GET')

  await service.remove('save-local-only-1')
  assert.equal(requests[3].init.method, 'DELETE')
  assert.deepEqual(store.get('chroniclePublications'), [])
})

test('lists only non-secret local publication summaries for campaign badges', () => {
  const { service, store } = createHarness(async () => Response.json({}))
  store.set('chroniclePublications', [{
    saveId: 'save-local-only-1',
    state: 'published',
    storyId: '00cd337e-0852-45bb-a15f-9b645f8db2bd',
    revision: 3,
    title: 'The Test Chronicle',
    publicUrl: 'https://galacticfilingcabinet.com/chronicles/00cd337e-0852-45bb-a15f-9b645f8db2bd',
    publisherSecret: 'must-never-cross-ipc',
  }])

  assert.deepEqual(service.listLocal(), [{
    saveId: 'save-local-only-1',
    state: 'published',
    title: 'The Test Chronicle',
    publicUrl: 'https://galacticfilingcabinet.com/chronicles/00cd337e-0852-45bb-a15f-9b645f8db2bd',
  }])
})

test('preserves the idempotency identifier when the first network request fails', async () => {
  let attempt = 0
  const requestBodies = []
  const { service, store } = createHarness(async (_url, init) => {
    attempt += 1
    requestBodies.push(JSON.parse(init.body))
    if (attempt === 1) throw new Error('offline')
    return Response.json(receiptResponse(), { status: 201 })
  })

  await assert.rejects(service.publish(samplePublication()), (error) => (
    error instanceof ChroniclePublishingError && error.code === 'network_error'
  ))
  const pending = store.get('chroniclePublications')[0]
  assert.match(pending.clientPublicationId, /^[0-9a-f-]{36}$/)
  assert.equal(pending.state, 'failed')
  assert.equal(service.listLocal()[0].state, 'failed')

  await service.publish(samplePublication())
  assert.equal(requestBodies[0].client_publication_id, requestBodies[1].client_publication_id)
})

test('rejects chunked responses exceeding the size limit without buffering unboundedly', async () => {
  const { service } = createHarness(async () => {
    const oversizedChunk = new Uint8Array(70 * 1024).fill(97)
    return {
      ok: true,
      status: 201,
      headers: { get: () => null },
      body: new ReadableStream({
        start(controller) {
          controller.enqueue(oversizedChunk)
          controller.close()
        },
      }),
    }
  })

  await assert.rejects(service.publish(samplePublication()), (error) => (
    error instanceof ChroniclePublishingError && error.code === 'invalid_response'
  ))
})

test('aborts stalled response body reads when the real request timeout expires', async () => {
  const { service } = createHarness(async (_url, init) => ({
    ok: true,
    status: 201,
    headers: { get: () => null },
    text: () => new Promise((_resolve, reject) => {
      // Stands in for the open socket of a real stalled read. The service's timeout timer is
      // unref'd, so without a ref'd handle Node 22 exits the file before the abort fires.
      const socket = setInterval(() => {}, 1000)
      init.signal.addEventListener('abort', () => {
        clearInterval(socket)
        const err = new Error('The operation was aborted')
        err.name = 'AbortError'
        reject(err)
      })
    }),
  }), { requestTimeoutMs: 25 })

  await assert.rejects(service.publish(samplePublication()), (error) => (
    error instanceof ChroniclePublishingError && error.code === 'timeout'
  ))

  let readerAborted = false
  const { service: streamingService } = createHarness(async (_url, init) => ({
    ok: true,
    status: 201,
    headers: { get: () => null },
    body: {
      getReader: () => ({
        read: () => new Promise((_resolve, reject) => {
          const socket = setInterval(() => {}, 1000)
          init.signal.addEventListener('abort', () => {
            clearInterval(socket)
            readerAborted = true
            const err = new Error('The operation was aborted')
            err.name = 'AbortError'
            reject(err)
          })
        }),
        cancel: async () => {},
        releaseLock: () => {},
      }),
    },
  }), { requestTimeoutMs: 25 })

  await assert.rejects(streamingService.publish(samplePublication()), (error) => (
    error instanceof ChroniclePublishingError && error.code === 'timeout'
  ))
  assert.equal(readerAborted, true)
})

test('malformed 2xx receipt transitions initial publication to failed and late failures never clobber published receipts', async () => {
  const { service, store } = createHarness(async () => Response.json({}, { status: 201 }))
  await assert.rejects(service.publish(samplePublication()), (error) => (
    error instanceof ChroniclePublishingError && error.code === 'invalid_response'
  ))
  assert.equal(store.get('chroniclePublications')[0].state, 'failed')

  let releaseFirst
  let call = 0
  const { service: raceService } = createHarness(async () => {
    call += 1
    if (call === 1) {
      await new Promise((resolve) => { releaseFirst = resolve })
      throw new Error('late network error')
    }
    return Response.json(receiptResponse(1), { status: 201 })
  })

  const first = raceService.publish(samplePublication())
  const second = await raceService.publish(samplePublication())
  assert.equal(second.revision, 1)
  releaseFirst()
  await assert.rejects(first, (error) => (
    error instanceof ChroniclePublishingError && error.code === 'network_error'
  ))
  assert.equal(raceService.listLocal()[0].state, 'published')
  assert.equal(raceService.listLocal()[0].publicUrl, receiptResponse(1).public_url)
})

test('oversized Content-Length aborts signal and cancels the body stream', async () => {
  let signalAborted = false
  let bodyCancelled = false
  const { service } = createHarness(async (_url, init) => {
    init.signal.addEventListener('abort', () => { signalAborted = true })
    return {
      ok: true,
      status: 201,
      headers: { get: (name) => (name.toLowerCase() === 'content-length' ? String(100 * 1024) : null) },
      body: {
        cancel: async () => { bodyCancelled = true },
      },
    }
  })

  await assert.rejects(service.publish(samplePublication()), (error) => (
    error instanceof ChroniclePublishingError && error.code === 'invalid_response'
  ))
  assert.equal(signalAborted, true)
  assert.equal(bodyCancelled, true)
})

test('refuses to create a management key without encrypted credential storage', async () => {
  const service = createChroniclePublishingService({
    store: new MemoryStore(),
    getSecret: () => null,
    setSecret: () => {},
    secretStoreKey: 'chronicle-secret',
    isEncryptionAvailable: () => false,
    fetchImpl: async () => Response.json({}),
  })

  await assert.rejects(service.ensurePublisherIdentity(), (error) => (
    error instanceof ChroniclePublishingError && error.code === 'secure_storage_unavailable'
  ))
})

test('rejects a service response that points outside the canonical story origin', async () => {
  const { service } = createHarness(async () => Response.json({
    ...receiptResponse(),
    public_url: 'https://evil.example/steal-management-key',
  }, { status: 201 }))

  await assert.rejects(service.publish(samplePublication()), (error) => (
    error instanceof ChroniclePublishingError && error.code === 'invalid_response'
  ))
})

test('allows plaintext publishing endpoints only on the local loopback interface', () => {
  assert.throws(() => createChroniclePublishingService({
    store: new MemoryStore(),
    getSecret: () => null,
    setSecret: () => {},
    secretStoreKey: 'chronicle-secret',
    isEncryptionAvailable: () => true,
    fetchImpl: async () => Response.json({}),
    apiBaseUrl: 'http://publishing.example/api/chronicles',
  }), /Invalid Chronicle publishing API URL/)

  assert.doesNotThrow(() => createChroniclePublishingService({
    store: new MemoryStore(),
    getSecret: () => null,
    setSecret: () => {},
    secretStoreKey: 'chronicle-secret',
    isEncryptionAvailable: () => true,
    fetchImpl: async () => Response.json({}),
    apiBaseUrl: 'http://127.0.0.1:8792/api/chronicles',
  }))
})

test('local preview validates the sender and requires no network, keyring or receipt', async () => {
  const { service, store, secrets } = createHarness(() => assert.fail('preview contacted the service'), {
    isEncryptionAvailable: () => assert.fail('preview touched secure storage'),
    getSecret: () => assert.fail('preview read the publisher secret'),
  })
  const handlers = new Map()
  const trusted = {}
  registerChroniclePublishingIpcHandlers({
    ipcMain: { handle: (name, handler) => handlers.set(name, handler) },
    validateSender(event) { if (event !== trusted) throw new Error('untrusted') },
    service,
  })
  const prepare = handlers.get('chronicle-publishing:preview')
  const story = samplePublication({ title: '  The Test Chronicle  ' })
  const chapter = story.document.chapters[0]
  chapter.summary = ''
  Object.assign(chapter, { id: 'private', model: 'private', provider: 'private', manual_edit_locked: true })
  await assert.rejects(prepare({}, story), /untrusted/)
  const result = await prepare(trusted, story)
  assert.equal(result.ok, true)
  assert.deepEqual(Object.keys(result.data).sort(), ['document', 'empire_name', 'language', 'title', 'visibility'])
  assert.equal(result.data.title, 'The Test Chronicle')
  assert.equal(result.data.document.chapters[0].summary, chapter.title)
  assert.doesNotMatch(JSON.stringify(result), /save-local-only-1|private|manual_edit_locked/)
  chapter.summary = '  \n '
  assert.equal((await prepare(trusted, story)).data.document.chapters[0].summary, chapter.title)
  for (const [field, limit] of [['title', 160], ['narrative', 50000]]) {
    const saved = chapter[field]
    chapter[field] = 'x'.repeat(limit)
    assert.equal((await prepare(trusted, story)).ok, true)
    chapter[field] += 'x'
    const { error } = await prepare(trusted, story)
    assert.equal(error.code, 'chapter_too_long')
    assert.deepEqual(error.chapterLimit, { number: chapter.number, field, limit })
    chapter[field] = saved
  }
  chapter.summary = 42
  assert.equal((await prepare(trusted, story)).ok, false)
  const empty = await prepare(trusted, samplePublication({ document: { chapters: [] } }))
  assert.equal(empty.error.code, 'empty_chronicle')
  assert.equal(store.values.size, 0)
  assert.equal(secrets.size, 0)
})

test('a saved unlisted receipt can be previewed offline without touching its secret', async () => {
  let online = true
  let requests = 0
  const { service, store } = createHarness(async () => {
    requests++
    return Response.json(receiptResponse(1), { status: 201 })
  }, { isEncryptionAvailable: () => {
    assert.ok(online)
    return true
  } })
  const created = await service.publish(samplePublication())
  const before = structuredClone(store.get('chroniclePublications'))
  online = false
  const status = await service.getStatus('save-local-only-1', { localOnly: true })
  assert.deepEqual(status, { state: 'published', receipt: created })
  assert.equal(requests, 1)
  assert.deepEqual(store.get('chroniclePublications'), before)
})

test('a story that is already gone from the website can be removed here too', async () => {
  const { service } = createHarness(async (_url, init) => init.method === 'DELETE'
    ? Response.json({ error: { code: 'not_found', message: 'Gone' } }, { status: 404 })
    : Response.json(receiptResponse(1), { status: 201 }))
  await service.publish(samplePublication())
  assert.deepEqual(await service.remove('save-local-only-1'), { removed: true })
  assert.equal((await service.getStatus('save-local-only-1', { localOnly: true })).state, 'unpublished')
})

for (const late of ['gone', 'found']) {
  test(`a late status reply (${late}) does not replace a newer publication`, async () => {
    let answerStatus
    const { service, store } = createHarness(async (_url, init) => {
      if (init.method === 'GET') return new Promise(resolve => { answerStatus = resolve })
      return Response.json(receiptResponse(init.method === 'PUT' ? 2 : 1))
    })
    await service.publish(samplePublication())
    const status = service.getStatus('save-local-only-1')
    await new Promise(resolve => setImmediate(resolve))
    await service.publish(samplePublication())
    answerStatus(late === 'gone'
      ? Response.json({ error: { code: 'not_found', message: 'Gone' } }, { status: 404 })
      : Response.json(receiptResponse(1)))
    assert.equal((await status).receipt.revision, 2)
    assert.equal(store.get('chroniclePublications')[0].revision, 2)
  })
}

test('colour codes, empty blocks and a long summary do not stop a Chronicle from being published', () => {
  const publication = samplePublication({ empireName: '\u0015YTest\u0015! Directorate' })
  const [chapter] = publication.document.chapters
  chapter.summary = 'A long summary. '.repeat(100)
  chapter.sections.push({ type: 'quote', text: '  ', attribution: '' })
  const normalized = normalizePublicationPayload(publication)
  assert.equal(normalized.empireName, 'Test Directorate')
  assert.equal(normalized.document.chapters[0].sections.length, 1)
  assert.ok(normalized.document.chapters[0].summary.length <= 1000)
  assert.ok(normalized.document.chapters[0].summary.endsWith('…'))
})
