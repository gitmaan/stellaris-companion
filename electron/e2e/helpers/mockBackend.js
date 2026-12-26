const http = require('http')
const { randomUUID } = require('crypto')
const { resolveLanguage } = require('../../main/language')

function buildChronicleText(narrative) {
  return `### THE CURRENT ERA\n**2200.01.01 - Present**\n\n${narrative}`
}

function baseChronicleResponse({ narrative, eventsCovered, cached, chapters = [], revision = 'mock-1', coverageDate = '2205.01.01', language = 'en' }) {
  return {
    chapters,
    language: resolveLanguage(language, language),
    chronicle_revision: revision,
    coverage_date: coverageDate,
    current_era: {
      start_date: '2200.01.01',
      coverage_date: coverageDate,
      narrative,
      events_covered: eventsCovered,
      sections: [
        {
          type: 'prose',
          text: narrative,
          attribution: '',
        },
      ],
    },
    pending_chapters: 0,
    message: null,
    chronicle: buildChronicleText(narrative),
    cached,
    event_count: eventsCovered,
    generated_at: '2026-03-06T00:00:00Z',
  }
}

function buildEmptyChronicleResponse(language = 'en') {
  return {
    chapters: [],
    language: resolveLanguage(language, language),
    current_era: null,
    pending_chapters: 0,
    message: null,
    chronicle: '',
    cached: false,
    event_count: 0,
    generated_at: '',
  }
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = []
    req.on('data', (chunk) => chunks.push(chunk))
    req.on('end', () => {
      if (chunks.length === 0) {
        resolve({})
        return
      }
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString('utf8')))
      } catch (error) {
        reject(error)
      }
    })
    req.on('error', reject)
  })
}

function sendJson(res, statusCode, payload) {
  res.writeHead(statusCode, { 'Content-Type': 'application/json' })
  res.end(JSON.stringify(payload))
}

function createMockChronicleBackend(options = {}) {
  let server = null
  let phase = 'initial'
  let healthUpdatedAt = 1_000
  let publication = null
  let chronicleError = options.chronicleError ?? null
  let eraWaitMs = 0
  let healthOverrides = {}
  let advisorCustomInstructions = ''
  const chronicleCustomInstructionsBySave = new Map(Object.entries(options.chronicleCustomInstructions ?? {}))
  let retryIngestionRequests = 0
  const conversations = new Map((options.conversations ?? []).map(item => [item.id, structuredClone(item)]))
  let revision = 1
  let chapters = structuredClone(options.chapters ?? [])
  const chapterUndo = new Map()
  const chronicleRequests = []
  let liveChronicle = options.liveChronicle ?? null
  const chatRequests = []
  const publicationRequests = []
  const publishedStoryId = options.publishedStoryId ?? '84b66f39-ccab-4d60-8d50-82b34537cb5d'
  const initialEventsCovered = options.initialEventsCovered ?? 2
  const advancedEventsCovered = options.advancedEventsCovered ?? 5
  const initialNarrative = options.initialNarrative ?? 'Old teaser.'
  const updatedNarrative = options.updatedNarrative ?? 'Updated after visible refresh.'
  const balancedThreshold = options.balancedThreshold ?? 3
  const enhancedThreshold = options.enhancedThreshold ?? 1
  let campaigns = (options.campaigns ?? [{
    saveId: 'save-1',
    empireName: 'United Nations of Earth',
    displayLabel: null,
    current: true,
    trashed: false,
    hasChronicle: true,
    canUndoReset: false,
    sessionCount: 1,
    snapshotCount: 3,
    eventCount: initialEventsCovered,
  }]).map(campaign => ({ ...campaign }))

  const healthPayload = () => ({
    status: 'ok',
    save_loaded: true,
    save_id: 'save-1',
    snapshot_count: phase === 'initial' ? 3 : 4,
    ...(process.env.STELLARIS_BACKEND_INSTANCE_NONCE
      ? { instance_nonce: process.env.STELLARIS_BACKEND_INSTANCE_NONCE }
      : {}),
    empire_name: 'United Nations of Earth',
    game_date: phase === 'initial' ? '2205.01.01' : '2208.01.01',
    precompute_ready: true,
    advisor_provider: options.advisorProvider ?? 'gemini',
    advisor_configured: options.advisorConfigured ?? true,
    chronicle_provider: options.chronicleProvider ?? options.advisorProvider ?? 'gemini',
    chronicle_configured: options.chronicleConfigured ?? true,
    empire_type: 'standard',
    empire_ethics: ['egalitarian', 'xenophile'],
    empire_civics: ['idealistic_foundation'],
    empire_authority: 'democratic',
    empire_origin: 'prosperous_unification',
    ingestion: {
      updated_at: healthUpdatedAt,
      t2_updated_at: healthUpdatedAt,
      current_save_path: 'C:\\\\mock\\\\save.sav',
    },
  })

  const currentHealthPayload = () => ({ ...healthPayload(), ...healthOverrides })

  const sessionsPayload = () => ({
    sessions: [
      {
        id: 'session-1',
        save_id: 'save-1',
        empire_name: 'United Nations of Earth',
        started_at: 1,
        ended_at: null,
        first_game_date: '2200.01.01',
        last_game_date: phase === 'initial' ? '2205.01.01' : '2208.01.01',
        snapshot_count: phase === 'initial' ? 3 : 4,
        is_active: true,
      },
    ],
  })

  const playthroughsPayload = (language = 'en') => ({
    current_save_id: campaigns.find(campaign => campaign.current)?.saveId || null,
    language: resolveLanguage(language, language),
    playthroughs: campaigns.map((campaign, index) => ({
      save_id: campaign.saveId,
      empire_name: campaign.empireName,
      display_name: campaign.displayLabel || campaign.empireName,
      display_label: campaign.displayLabel,
      latest_session_id: campaign.sessionId || `session-${index + 1}`,
      first_game_date: campaign.firstGameDate || '2200.01.01',
      last_game_date: campaign.lastGameDate || (
        campaign.current && phase === 'advanced' ? '2208.01.01' : '2205.01.01'
      ),
      first_seen_at: 1,
      last_played_at: 2 + index,
      session_count: campaign.sessionCount ?? 1,
      snapshot_count: campaign.snapshotCount ?? 0,
      event_count: campaign.eventCount ?? 0,
      has_chronicle: campaign.hasChronicle ?? false,
      cached_languages: campaign.hasChronicle ? [resolveLanguage(language, language)] : [],
      chapter_count: 0,
      total_chapter_count: 0,
      has_current_era: campaign.hasChronicle ?? false,
      can_undo_reset: campaign.canUndoReset ?? false,
      is_current: campaign.current ?? false,
      is_trashed: campaign.trashed ?? false,
      trashed_at: campaign.trashed ? 1 : null,
    })),
  })

  const eraOverrides = { ...options.currentEra }
  const buildChronicleResponse = args => {
    const response = baseChronicleResponse(args)
    Object.assign(response.current_era, eraOverrides)
    return response
  }

  const chroniclePayload = (body) => {
    if (body.force_refresh && eraOverrides.context_stale && !eraOverrides.manual_edit_locked) {
      Object.assign(eraOverrides, { context_stale: false, narrative: updatedNarrative, sections: null })
    }
    const language = resolveLanguage(body.language, body.language)
    if (options.emptyChronicle) return buildEmptyChronicleResponse(language)
    if (phase === 'initial') {
      return buildChronicleResponse({
        narrative: initialNarrative,
        eventsCovered: initialEventsCovered,
        cached: false,
        chapters,
        revision: `mock-${revision}`,
        language,
      })
    }

    if (body.chapter_only) {
      return buildChronicleResponse({
        narrative: initialNarrative,
        eventsCovered: initialEventsCovered,
        cached: true,
        chapters,
        revision: `mock-${revision}`,
        language,
      })
    }

    if (body.refresh_mode === 'manual' && !body.force_refresh) return buildChronicleResponse({ narrative: initialNarrative, eventsCovered: initialEventsCovered, cached: true, chapters, revision: `mock-${revision}`, language })
    if (body.refresh_mode === 'passive' && eraWaitMs) {
      return {
        ...buildChronicleResponse({ narrative: initialNarrative, eventsCovered: initialEventsCovered, cached: true, chapters, revision: `mock-${revision}`, language }),
        era_refresh_after_ms: eraWaitMs,
      }
    }
    const refreshMode = body.refresh_mode === 'enhanced' ? 'enhanced' : 'balanced'
    const eventGrowth = Math.max(0, advancedEventsCovered - initialEventsCovered)
    const threshold = refreshMode === 'enhanced' ? enhancedThreshold : balancedThreshold
    if (eventGrowth < threshold) {
      return buildChronicleResponse({
        narrative: initialNarrative,
        eventsCovered: initialEventsCovered,
        cached: true,
        chapters,
        revision: `mock-${revision}`,
        language,
      })
    }

    return buildChronicleResponse({
      narrative: updatedNarrative,
      eventsCovered: advancedEventsCovered,
      cached: false,
      chapters,
      revision: `mock-${revision}`,
      coverageDate: '2208.01.01',
      language,
    })
  }

  const publicationPayload = () => ({
    story_id: publishedStoryId,
    public_url: `https://galacticfilingcabinet.com/chronicles/${publishedStoryId}`,
    revision: publication.revision,
    visibility: publication.visibility,
    moderation_status: publication.visibility === 'discoverable' ? 'pending' : 'not_required',
    published_at: publication.publishedAt,
    updated_at: publication.updatedAt,
  })

  async function handler(req, res) {
    const url = new URL(req.url, 'http://127.0.0.1')

    if (url.pathname.match(/^\/api\/playthroughs\/[^/]+\/story$/) && options.story) {
      if (req.method === 'POST') {
        const body = await readJsonBody(req)
        if (options.storyConflict) {
          sendJson(res, 409, { detail: { code: 'STORY_CHANGED', error: 'Story changed' } })
          return
        }
        options.storyCandidates ??= options.story.candidates
        options.story = {
          ...options.story,
          // Like the backend, only an active link hides the earlier empires.
          candidates: body.predecessor_save_id ? [] : options.storyCandidates,
          decision: body.predecessor_save_id ? 'continue' : 'separate',
          status: body.predecessor_save_id ? 'continued' : 'separate',
          parts: body.predecessor_save_id ? options.storyParts : [],
          offer_revision: 'story-accepted',
        }
      }
      sendJson(res, 200, options.story)
      return
    }

    if (req.method === 'GET' && url.pathname === '/api/health') {
      sendJson(res, 200, currentHealthPayload())
      return
    }

    if (req.method === 'GET' && url.pathname === '/api/diagnostics' && options.diagnostics) {
      sendJson(res, 200, options.diagnostics)
      return
    }

    if (req.method === 'POST' && url.pathname === '/api/ingestion/retry') {
      retryIngestionRequests += 1
      const response = options.onRetryIngestion ? await options.onRetryIngestion() : null
      sendJson(res, 200, response ?? { ok: true, requeued: true })
      return
    }

    if (url.pathname === '/api/chronicle-custom-instructions' && ['GET', 'POST'].includes(req.method)) {
      if (options.chronicleCustomError) { sendJson(res, 500, { detail: { error: 'Database is busy' } }); return }
      if (req.method === 'GET') {
        const rawSaveId = url.searchParams.get('save_id')
        const targetSaveId = (rawSaveId && rawSaveId.trim()) || currentHealthPayload().save_id || null
        if (!targetSaveId) {
          sendJson(res, 200, { custom_instructions: null, persisted: false, error: 'No save loaded' })
          return
        }
        sendJson(res, 200, {
          custom_instructions: chronicleCustomInstructionsBySave.get(targetSaveId) || null,
          persisted: true,
        })
        return
      }
      const body = await readJsonBody(req)
      const rawSaveId = typeof body.save_id === 'string' ? body.save_id.trim() : ''
      const targetSaveId = rawSaveId || currentHealthPayload().save_id || null
      if (!targetSaveId) {
        sendJson(res, 200, { custom_instructions: null, persisted: false, error: 'No save loaded' })
        return
      }
      const custom = String(body.custom_instructions || '').trim().slice(0, 500)
      if (custom) chronicleCustomInstructionsBySave.set(targetSaveId, custom)
      else chronicleCustomInstructionsBySave.delete(targetSaveId)
      sendJson(res, 200, { custom_instructions: custom || null, persisted: true })
      return
    }

    if (url.pathname === '/api/session-advisor-custom' && ['GET', 'POST'].includes(req.method)) {
      if (options.advisorCustomError) { sendJson(res, 500, { detail: { error: 'Database is busy' } }); return }
      if (req.method === 'POST') advisorCustomInstructions = String((await readJsonBody(req)).custom_instructions || '').trim()
      sendJson(res, 200, { custom_instructions: advisorCustomInstructions || null, persisted: true })
      return
    }

    if (req.method === 'GET' && url.pathname === '/api/sessions') {
      sendJson(res, 200, sessionsPayload())
      return
    }

    if (req.method === 'GET' && url.pathname === '/api/playthroughs') {
      sendJson(res, 200, playthroughsPayload(url.searchParams.get('language')))
      return
    }

    if (req.method === 'GET' && url.pathname === '/api/history/storage') {
      sendJson(res, 200, options.historyStorage ?? {
        path: '/tmp/stellaris-companion/stellaris_history.db',
        bytes: 18 * 1024 * 1024,
        files: { database: 16 * 1024 * 1024, working: 2 * 1024 * 1024 },
      })
      return
    }

    if (req.method === 'POST' && url.pathname === '/api/history/backup') {
      const body = await readJsonBody(req)
      sendJson(res, 200, {
        path: body.destination,
        bytes: options.historyStorage?.bytes ?? 18 * 1024 * 1024,
      })
      return
    }

    const conversationMatch = url.pathname.match(/^\/api\/playthroughs\/([^/]+)\/conversations(?:\/([^/]+))?$/)
    if (conversationMatch) {
      const saveId = decodeURIComponent(conversationMatch[1])
      const id = conversationMatch[2] && decodeURIComponent(conversationMatch[2])
      if (options.historyUnavailable) { sendJson(res, 503, { detail: { error: 'Chat history unavailable', code: 'CHAT_HISTORY_UNAVAILABLE' } }); return }
      if (req.method === 'GET' && !id) {
        sendJson(res, 200, { conversations: [...conversations.values()].filter(item => item.save_id === saveId).map(({ turns, ...item }) => item).sort((a, b) => b.updated_at - a.updated_at) })
      } else if (req.method === 'POST' && !id) {
        const conversation = { id: randomUUID(), save_id: saveId, title: '', created_at: Date.now() / 1000, updated_at: Date.now() / 1000, turn_count: 0, last_game_date: null }
        conversations.set(conversation.id, { ...conversation, turns: [] })
        sendJson(res, 200, { conversation })
      } else if (req.method === 'GET' && id) {
        const saved = conversations.get(id)
        if (!saved || saved.save_id !== saveId) sendJson(res, 404, { detail: { error: 'Chat not found' } })
        else {
          const { turns, ...conversation } = saved
          const before = url.searchParams.get('before_turn_id')
          const end = before ? turns.findIndex(turn => turn.id === before) : turns.length
          const start = Math.max(0, end - Number(url.searchParams.get('limit') || 150))
          sendJson(res, 200, { conversation, turns: turns.slice(start, end), has_more: start > 0 })
        }
      }
      return
    }

    const chapterEventsMatch = url.pathname.match(/^\/api\/playthroughs\/([^/]+)\/chronicle\/chapters\/(\d+)\/events$/)
    if (req.method === 'GET' && chapterEventsMatch) {
      const saveId = decodeURIComponent(chapterEventsMatch[1])
      const number = Number(chapterEventsMatch[2])
      const chapter = chapters.find(item => item.number === number)
      if (!chapter) { sendJson(res, 404, { detail: { error: 'Chapter not found' } }); return }
      sendJson(res, 200, {
        save_id: saveId,
        chapter_number: number,
        title: chapter.title,
        start_date: chapter.start_date,
        end_date: chapter.end_date,
        source: 'recorded_bundle',
        total_event_count: 1,
        partial_coverage: Boolean(options.partialEventCoverage),
        events: options.chapterEvents ?? [
          { id: 1, game_date: chapter.start_date, event_type: 'first_contact', summary: 'Mock recorded event.' },
        ],
      })
      return
    }

    const chapterMatch = url.pathname.match(/^\/api\/playthroughs\/([^/]+)\/chronicle\/chapters\/(\d+)(\/undo)?$/)
    if (chapterMatch) {
      const body = await readJsonBody(req)
      const number = Number(chapterMatch[2])
      await options.onChapterChange?.({ save_id: decodeURIComponent(chapterMatch[1]), number, undo: Boolean(chapterMatch[3]) })
      if (body.expected_revision !== `mock-${revision}` || options.editConflict) {
        sendJson(res, 409, { detail: { error: 'Chapter changed', code: 'CHRONICLE_CONFLICT' } }); return
      }
      const index = chapters.findIndex(chapter => chapter.number === number)
      if (index < 0) { sendJson(res, 404, { detail: { error: 'Chapter not found' } }); return }
      if (chapterMatch[3]) {
        chapters[index] = chapterUndo.get(number)
        chapterUndo.delete(number)
      } else {
        chapterUndo.set(number, structuredClone(chapters[index]))
        chapters[index] = { ...chapters[index], title: body.title, narrative: body.narrative, sections: null, summary: '', manual_edit_locked: true }
      }
      chapters[index].can_undo = chapterUndo.has(number)
      eraOverrides.context_stale = true
      revision += 1
      sendJson(res, 200, buildChronicleResponse({ narrative: initialNarrative, eventsCovered: initialEventsCovered, cached: true, chapters, revision: `mock-${revision}`, language: body.language }))
      return
    }

    const playthroughMatch = url.pathname.match(/^\/api\/playthroughs\/([^/]+)(?:\/([^/]+))?$/)
    if (playthroughMatch) {
      const saveId = decodeURIComponent(playthroughMatch[1])
      const action = playthroughMatch[2] || null
      const campaign = campaigns.find(item => item.saveId === saveId)
      if (!campaign) {
        sendJson(res, 404, { detail: { error: 'Playthrough not found' } })
        return
      }

      if (req.method === 'GET' && action === 'timeline') {
        sendJson(res, 200, {
          save_id: saveId,
          total_snapshots: 2,
          point_count: 2,
          downsampled: false,
          first_date: '2200.01.01',
          last_date: campaign.lastDate || '2250.01.01',
          points: [
            {
              snapshot_id: 1,
              game_date: '2200.01.01',
              captured_at: 1700000000,
              military_power: 400,
              colony_count: 1,
              wars_count: 0,
              energy_net: 12.5,
              alloys_net: 14.0,
              tech_power: 100,
              economy_power: 200,
              total_pops: 30,
              research_total: 45.0,
              trade_net: 18.0,
            },
            {
              snapshot_id: 2,
              game_date: campaign.lastDate || '2250.01.01',
              captured_at: 1700003600,
              military_power: 3500,
              colony_count: 4,
              wars_count: 0,
              energy_net: 48.0,
              alloys_net: 42.5,
              tech_power: 620,
              economy_power: 980,
              total_pops: 112,
              research_total: 240.0,
              trade_net: 65.0,
            },
          ],
          milestones: [],
        })
        return
      }

      if (req.method === 'GET' && action === 'catchup') {
        sendJson(res, 200, {
          save_id: saveId,
          empire_name: campaign.displayLabel || campaign.empireName,
          has_history: true,
          comparison_basis: 'within_session',
          session_count: 1,
          snapshot_count: 2,
          from_date: '2200.01.01',
          to_date: campaign.lastDate || '2250.01.01',
          years_elapsed: 50.0,
          current: {
            military_power: 3500,
            colony_count: 4,
            wars_count: 0,
            energy_net: 48.0,
            alloys_net: 42.5,
            tech_power: 620,
            economy_power: 980,
            total_pops: 112,
            research_total: 240.0,
            trade_net: 65.0,
          },
          previous: {
            military_power: 400,
            colony_count: 1,
            wars_count: 0,
            energy_net: 12.5,
            alloys_net: 14.0,
            tech_power: 100,
            economy_power: 200,
            total_pops: 30,
            research_total: 45.0,
            trade_net: 18.0,
          },
          deltas: {
            military_power: 3100,
            colony_count: 3,
            wars_count: 0,
            energy_net: 35.5,
            alloys_net: 28.5,
            tech_power: 520,
            economy_power: 780,
            total_pops: 82,
            research_total: 195.0,
            trade_net: 47.0,
          },
          recent_events: options.recentEvents ?? [],
          latest_chapter: null,
          current_era_excerpt: null,
        })
        return
      }

      if (req.method === 'GET' && action === 'chronicle') {
        if (liveChronicle) {
          sendJson(res, 200, liveChronicle.read(saveId))
          return
        }
        sendJson(res, 200, campaign.hasChronicle
          ? buildChronicleResponse({
            narrative: campaign.narrative || initialNarrative,
            eventsCovered: campaign.eventCount ?? initialEventsCovered,
            cached: true,
            chapters,
            revision: `mock-${revision}`,
            language: url.searchParams.get('language'),
          })
          : buildEmptyChronicleResponse(url.searchParams.get('language')))
        return
      }

      if (req.method === 'POST' && action === 'label') {
        const body = await readJsonBody(req)
        campaign.displayLabel = body.display_label || null
        sendJson(res, 200, { save_id: saveId, display_label: campaign.displayLabel })
        return
      }

      if (req.method === 'POST' && action === 'trash') {
        if (campaign.current) {
          sendJson(res, 409, { detail: { error: 'The currently loaded campaign cannot be moved to Trash' } })
          return
        }
        campaign.trashed = true
        sendJson(res, 200, { save_id: saveId, trashed: true })
        return
      }

      if (req.method === 'POST' && action === 'restore') {
        campaign.trashed = false
        sendJson(res, 200, { save_id: saveId, trashed: false })
        return
      }

      if (req.method === 'POST' && action === 'reset-chronicle') {
        campaign.hasChronicle = false
        campaign.canUndoReset = true
        sendJson(res, 200, { save_id: saveId, reset: true, can_undo: true })
        return
      }

      if (req.method === 'POST' && action === 'undo-reset') {
        campaign.hasChronicle = true
        campaign.canUndoReset = false
        sendJson(res, 200, { save_id: saveId, restored: true })
        return
      }

      if (req.method === 'DELETE' && !action && campaign.trashed && url.searchParams.get('confirm') === 'true') {
        campaigns = campaigns.filter(item => item.saveId !== saveId)
        sendJson(res, 200, { save_id: saveId, deleted: true, counts: {} })
        return
      }
    }

    if (req.method === 'POST' && (url.pathname === '/api/chat' || url.pathname === '/api/chat/stream')) {
      const isStream = url.pathname === '/api/chat/stream'
      const body = await readJsonBody(req)
      chatRequests.push(body)
      if (isStream && options.onChatStream?.(res, body, chatRequests.length)) return
      if (options.chatError) {
        sendJson(res, options.chatError.status ?? 502, {
          detail: {
            error: options.chatError.error ?? 'Provider request failed',
            code: options.chatError.code ?? 'PROVIDER_REQUEST_FAILED',
            ...(options.chatError.reference ? { reference: options.chatError.reference } : {}),
          },
        })
        return
      }
      if (body.conversation_id && !options.historyUnavailable && !conversations.has(body.conversation_id)) { sendJson(res, 404, { detail: { error: 'Conversation not found' } }); return }
      const source = currentHealthPayload()
      const saveId = body.save_id || source.save_id
      const id = body.conversation_id || randomUUID()
      let aborted = false
      if (isStream) {
        res.on('close', () => {
          if (!res.writableEnded) aborted = true
        })
      }
      const text = options.onChat ? await options.onChat(body) : (options.chatResponse ?? 'Mock strategic response.')
      if (isStream && aborted) {
        if (!res.writableEnded) res.end()
        return
      }
      const response = {
        text,
        game_date: body.chronicle_event?.game_date ?? source.game_date,
        chronicle_event: body.chronicle_event ?? null,
        response_time_ms: 12,
        model: options.chatModel ?? 'mock-advisor-model',
        model_display: options.chatModel ?? 'Mock Advisor Model',
        model_routing: options.chatModelRouting ?? null,
        completion: typeof options.chatCompletion === 'function' ? options.chatCompletion(body, chatRequests.length) : options.chatCompletion ?? null,
        provider: options.advisorProvider ?? 'gemini',
        save_id: saveId, conversation_id: id, turn_id: randomUUID(), history_saved: !options.historyUnavailable, source_hash: 'mock-source',
      }
      const saved = conversations.get(id) || { id, save_id: saveId, title: body.message, created_at: Date.now() / 1000, turns: [] }
      saved.turns.push({ ...response, id: response.turn_id, request_id: body.request_id, question: body.message, answer: response.text, created_at: Date.now() / 1000, language: resolveLanguage(body.language, body.language) })
      Object.assign(saved, { updated_at: Date.now() / 1000, turn_count: saved.turns.length, last_game_date: response.game_date, title: saved.title || body.message })
      if (!options.historyUnavailable) conversations.set(id, saved)
      if (isStream) {
        res.writeHead(200, {
          'Content-Type': 'text/event-stream',
          'Cache-Control': 'no-cache',
          'X-Accel-Buffering': 'no',
        })
        if (response.text) {
          res.write(`event: delta\ndata: ${JSON.stringify({ delta: response.text })}\n\n`)
        }
        res.write(`event: done\ndata: ${JSON.stringify(response)}\n\n`)
        res.end()
      } else {
        sendJson(res, 200, response)
      }
      return
    }

    if (req.method === 'POST' && url.pathname === '/api/chronicle/regenerate-chapter' && liveChronicle) {
      const { status = 200, body: answer } = await liveChronicle.write(await readJsonBody(req))
      sendJson(res, status, answer)
      return
    }

    if (req.method === 'POST' && url.pathname === '/api/chronicle') {
      const body = await readJsonBody(req)
      chronicleRequests.push({
        session_id: body.session_id,
        force_refresh: !!body.force_refresh,
        chapter_only: !!body.chapter_only,
        refresh_mode: body.refresh_mode || 'balanced',
      })
      if (liveChronicle) {
        const { status = 200, body: answer } = await liveChronicle.write(body)
        sendJson(res, status, answer)
        return
      }
      if (chronicleError) {
        chronicleError.beforeFailure?.()
        sendJson(res, chronicleError.status ?? 502, {
          detail: {
            error: chronicleError.error ?? 'Provider request failed',
            code: chronicleError.code ?? 'PROVIDER_REQUEST_FAILED',
            ...(chronicleError.retryAfterMs ? { retry_after_ms: chronicleError.retryAfterMs } : {}),
          },
        })
        return
      }
      sendJson(res, 200, chroniclePayload(body))
      return
    }

    if (req.method === 'POST' && url.pathname === '/api/chronicles') {
      const body = await readJsonBody(req)
      publicationRequests.push({ method: req.method, headers: req.headers, body })
      publication = {
        ...body,
        revision: 1,
        publishedAt: '2026-07-21T00:00:00.000Z',
        updatedAt: '2026-07-21T00:00:00.000Z',
      }
      sendJson(res, 201, publicationPayload())
      return
    }

    if (url.pathname === `/api/chronicles/${publishedStoryId}`) {
      if (!publication) {
        sendJson(res, 404, { error: { code: 'not_found', message: 'Story not found.' } })
        return
      }

      if (req.method === 'GET') {
        publicationRequests.push({ method: req.method, headers: req.headers, body: null })
        sendJson(res, 200, publicationPayload())
        return
      }

      if (req.method === 'PUT') {
        const body = await readJsonBody(req)
        publicationRequests.push({ method: req.method, headers: req.headers, body })
        publication = {
          ...publication,
          ...body,
          revision: publication.revision + 1,
          updatedAt: '2026-07-21T00:01:00.000Z',
        }
        sendJson(res, 200, publicationPayload())
        return
      }

      if (req.method === 'DELETE') {
        const body = await readJsonBody(req)
        publicationRequests.push({ method: req.method, headers: req.headers, body })
        publication = null
        res.writeHead(204)
        res.end()
        return
      }
    }

    sendJson(res, 404, { error: `Unhandled ${req.method} ${url.pathname}` })
  }

  function start(port = 0) {
    return new Promise((resolve, reject) => {
      server = http.createServer((req, res) => {
        Promise.resolve(handler(req, res)).catch((error) => {
          sendJson(res, 500, { error: error instanceof Error ? error.message : 'Mock backend failed' })
        })
      })
      server.once('error', reject)
      server.listen(port, '127.0.0.1', () => {
        const address = server.address()
        resolve(typeof address === 'object' && address ? address.port : port)
      })
    })
  }

  function stop() {
    return new Promise((resolve) => {
      if (!server) {
        resolve()
        return
      }
      server.close(() => {
        server = null
        resolve()
      })
    })
  }

  function advanceCampaign() {
    phase = 'advanced'
    healthUpdatedAt += 1_000
  }

  // Another part of the archive changed, such as a chapter edited in a connected AI app.
  function changeArchive(change = () => {}) {
    change(chapters)
    revision += 1
  }

  function setChronicleError(error) {
    chronicleError = error
  }

  async function waitForChronicleRequest(predicate, timeoutMs = 10_000) {
    const start = Date.now()
    while (Date.now() - start < timeoutMs) {
      for (const request of chronicleRequests) {
        if (predicate(request, chronicleRequests)) {
          return request
        }
      }
      await new Promise((resolve) => setTimeout(resolve, 50))
    }
    throw new Error('Timed out waiting for chronicle request')
  }

  async function waitForPublicationRequest(predicate, timeoutMs = 10_000) {
    const start = Date.now()
    while (Date.now() - start < timeoutMs) {
      for (const request of publicationRequests) {
        if (predicate(request, publicationRequests)) {
          return request
        }
      }
      await new Promise((resolve) => setTimeout(resolve, 50))
    }
    throw new Error('Timed out waiting for publication request')
  }

  return {
    start,
    stop,
    advanceCampaign,
    changeArchive,
    setChronicleCustomError: value => { options.chronicleCustomError = value },
    setAdvisorCustomError: value => { options.advisorCustomError = value },
    setHealth: (payload) => { healthOverrides = payload },
    setChatError: error => { options.chatError = error },
    setChronicleError,
    setLiveChronicle: live => { liveChronicle = live },
    setEraWait: ms => { eraWaitMs = ms },
    setHistoryUnavailable: value => { options.historyUnavailable = value },
    waitForChronicleRequest,
    waitForPublicationRequest,
    getChatRequests: () => [...chatRequests],
    getChronicleRequests: () => [...chronicleRequests],
    getPublicationRequests: () => [...publicationRequests],
    getRetryIngestionCount: () => retryIngestionRequests,
  }
}

module.exports = {
  createMockChronicleBackend,
}
