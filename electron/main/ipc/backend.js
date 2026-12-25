function assertValidChapterNumber(chapterNumber) {
  if (!Number.isInteger(chapterNumber) || chapterNumber < 1) {
    throw new Error('Invalid chapter_number: expected a positive integer')
  }
  return chapterNumber
}

function normalizeSaveId(rawSaveId) {
  return typeof rawSaveId === 'string' ? rawSaveId.trim() : ''
}

const LLM_REQUEST_TIMEOUT_MS = 390_000
const CHRONICLE_REQUEST_TIMEOUT_MS = 1_200_000
const DIAGNOSTICS_REQUEST_TIMEOUT_MS = 60_000

function registerBackendIpcHandlers({
  ipcMain,
  validateSender,
  callBackendApiEnvelope,
  streamBackendSse,
  getResolvedLanguage,
  restartBackend,
  requestStatusReplay,
}) {
  const withLanguage = (body = {}) => ({
    ...body,
    language: typeof getResolvedLanguage === 'function' ? getResolvedLanguage() : 'en',
  })

  const activeChatStreams = new Map()
  const monitoredSenders = new Set()

  const cancelStreamsForSender = (senderId) => {
    for (const [id, entry] of activeChatStreams.entries()) {
      if (entry.senderId === senderId) {
        activeChatStreams.delete(id)
        try {
          entry.controller.abort()
        } catch {
          // ignore
        }
      }
    }
  }

  const monitorSenderCleanup = (sender) => {
    if (!sender || typeof sender.id !== 'number' || monitoredSenders.has(sender.id)) return
    monitoredSenders.add(sender.id)
    const onNavigate = (_event, _url, isInPlace, isMainFrame) => {
      if (isMainFrame !== false && !isInPlace) {
        cancelStreamsForSender(sender.id)
      }
    }
    const onGone = () => {
      cancelStreamsForSender(sender.id)
    }
    if (typeof sender.on === 'function') {
      sender.on('did-start-navigation', onNavigate)
      sender.on('render-process-gone', onGone)
    }
    if (typeof sender.once === 'function') {
      sender.once('destroyed', () => {
        monitoredSenders.delete(sender.id)
        if (typeof sender.removeListener === 'function') {
          sender.removeListener('did-start-navigation', onNavigate)
          sender.removeListener('render-process-gone', onGone)
        }
        cancelStreamsForSender(sender.id)
      })
    }
  }

  const safeHandle = (channel, handler) => {
    ipcMain.handle(channel, async (event, ...args) => {
      try {
        validateSender(event)
      } catch (error) {
        return {
          ok: false,
          error: error instanceof Error ? error.message : 'IPC error',
          code: 'IPC_SENDER_INVALID',
        }
      }
      try {
        return await handler(...args)
      } catch (error) {
        return {
          ok: false,
          error: error instanceof Error ? error.message : 'IPC handler error',
          code: 'IPC_HANDLER_ERROR',
        }
      }
    })
  }

  const safeHandleWithEvent = (channel, handler) => {
    ipcMain.handle(channel, async (event, ...args) => {
      try {
        validateSender(event)
      } catch (error) {
        return {
          ok: false,
          error: error instanceof Error ? error.message : 'IPC error',
          code: 'IPC_SENDER_INVALID',
        }
      }
      try {
        return await handler(event, ...args)
      } catch (error) {
        return {
          ok: false,
          error: error instanceof Error ? error.message : 'IPC handler error',
          code: 'IPC_HANDLER_ERROR',
        }
      }
    })
  }

  safeHandle('backend:health', async () => {
    try {
      return await callBackendApiEnvelope('/api/health')
    } finally {
      requestStatusReplay?.()
    }
  })

  safeHandle('backend:diagnostics', async () => {
    return await callBackendApiEnvelope('/api/diagnostics', {
      timeoutMs: DIAGNOSTICS_REQUEST_TIMEOUT_MS,
    })
  })

  safeHandle('backend:chat-prepare', async () => {
    return await callBackendApiEnvelope('/api/chat/prepare', { method: 'POST' })
  })

  safeHandle('backend:chat', async ({ message, session_key, model, model_routing_mode, conversation_id, save_id, request_id, chronicle_event } = {}) => {
    return await callBackendApiEnvelope('/api/chat', {
      method: 'POST',
      timeoutMs: LLM_REQUEST_TIMEOUT_MS,
      body: JSON.stringify(withLanguage({
        message,
        session_key,
        conversation_id,
        save_id,
        request_id,
        chronicle_event,
        model: model || null,
        model_routing_mode: model_routing_mode || null,
      })),
    })
  })

  safeHandle('backend:restart', async () => {
    if (typeof restartBackend !== 'function') {
      return { ok: false, error: 'Backend restart is unavailable', code: 'RESTART_UNAVAILABLE' }
    }
    await restartBackend()
    return { ok: true, data: { restarted: true } }
  })

  safeHandleWithEvent('backend:chat-stream', async (event, { stream_id, message, session_key, model, model_routing_mode, conversation_id, save_id, request_id, chronicle_event } = {}) => {
    if (typeof streamBackendSse !== 'function') {
      return await callBackendApiEnvelope('/api/chat', {
        method: 'POST',
        timeoutMs: LLM_REQUEST_TIMEOUT_MS,
        body: JSON.stringify(withLanguage({
          message,
          session_key,
          conversation_id,
          save_id,
          request_id,
          chronicle_event,
          model: model || null,
          model_routing_mode: model_routing_mode || null,
        })),
      })
    }

    const streamId = typeof stream_id === 'string' ? stream_id.trim().slice(0, 128) : ''
    if (!streamId) {
      return { ok: false, error: 'Missing stream_id', code: 'INVALID_REQUEST' }
    }

    const sender = event.sender
    const senderId = typeof sender?.id === 'number' ? sender.id : null
    monitorSenderCleanup(sender)

    const existing = activeChatStreams.get(streamId)
    if (existing) {
      if (senderId !== null && existing.senderId !== null && existing.senderId !== senderId) {
        return { ok: false, error: 'Stream ID belongs to another window', code: 'STREAM_ID_CONFLICT' }
      }
      activeChatStreams.delete(streamId)
      try {
        existing.controller.abort()
      } catch {
        // ignore
      }
    }

    const controller = new AbortController()
    activeChatStreams.set(streamId, { controller, senderId })

    let doneData = null
    let streamError = null

    const emitToRenderer = (payload) => {
      if (!sender || (typeof sender.isDestroyed === 'function' && sender.isDestroyed())) return
      try {
        sender.send('backend-chat-stream', { stream_id: streamId, ...payload })
      } catch {
        // ignore destroyed webContents race
      }
    }

    try {
      await streamBackendSse('/api/chat/stream', {
        method: 'POST',
        signal: controller.signal,
        firstContentTimeoutMs: LLM_REQUEST_TIMEOUT_MS,
        body: JSON.stringify(withLanguage({
          message,
          session_key,
          conversation_id,
          save_id,
          request_id,
          chronicle_event,
          model: model || null,
          model_routing_mode: model_routing_mode || null,
        })),
        onEvent: ({ event: evName, data }) => {
          if (controller.signal.aborted) return
          if (evName === 'delta' && data && typeof data.delta === 'string') {
            emitToRenderer({ type: 'delta', delta: data.delta })
          } else if (evName === 'reset') {
            emitToRenderer({ type: 'reset' })
          } else if (evName === 'done' && data && typeof data === 'object') {
            doneData = data
          } else if (evName === 'error' && data && typeof data === 'object') {
            streamError = data
          }
        },
      })

      // If a durable `done` frame already arrived before Stop/EOF raced in, honor
      // the completed turn so the UI never labels a committed turn as unsaved.
      if (doneData) {
        return { ok: true, data: doneData }
      }
      if (controller.signal.aborted) {
        return { ok: false, error: 'Request cancelled', code: 'REQUEST_CANCELLED' }
      }
      if (streamError) {
        return {
          ok: false,
          error: typeof streamError.error === 'string' ? streamError.error : 'Request failed',
          code: typeof streamError.code === 'string' ? streamError.code : undefined,
          http_status: typeof streamError.http_status === 'number' ? streamError.http_status : undefined,
          details: typeof streamError.reference === 'string' ? { reference: streamError.reference } : undefined,
        }
      }
      return {
        ok: false,
        error: 'The Advisor stream closed before finishing.',
        code: 'BACKEND_STREAM_CLOSED',
      }
    } catch (error) {
      if (doneData) {
        return { ok: true, data: doneData }
      }
      if (controller.signal.aborted || error?.name === 'AbortError') {
        return { ok: false, error: 'Request cancelled', code: 'REQUEST_CANCELLED' }
      }
      if (error && error.name === 'BackendApiError') {
        return {
          ok: false,
          error: error.message,
          code: error.code,
          retry_after_ms: error.retryAfterMs,
          http_status: error.httpStatus,
          details: error.details,
        }
      }
      return {
        ok: false,
        error: error instanceof Error ? error.message : 'Request failed',
      }
    } finally {
      const current = activeChatStreams.get(streamId)
      if (current && current.controller === controller) {
        activeChatStreams.delete(streamId)
      }
    }
  })

  safeHandleWithEvent('backend:chat-cancel', async (event, { stream_id } = {}) => {
    const senderId = typeof event.sender?.id === 'number' ? event.sender.id : null
    const streamId = typeof stream_id === 'string' ? stream_id.trim() : ''
    let cancelled = false
    if (streamId) {
      const entry = activeChatStreams.get(streamId)
      if (entry && (senderId === null || entry.senderId === senderId)) {
        activeChatStreams.delete(streamId)
        try {
          entry.controller.abort()
        } catch {
          // ignore
        }
        cancelled = true
      }
    } else if (senderId !== null) {
      for (const [id, entry] of activeChatStreams.entries()) {
        if (entry.senderId === senderId) {
          activeChatStreams.delete(id)
          try {
            entry.controller.abort()
          } catch {
            // ignore
          }
          cancelled = true
        }
      }
    }
    return { ok: true, data: { cancelled } }
  })

  safeHandle('backend:sessions', async () => {
    return await callBackendApiEnvelope('/api/sessions')
  })

  safeHandle('backend:retry-ingestion', async () => {
    return await callBackendApiEnvelope('/api/ingestion/retry', {
      method: 'POST',
    })
  })

  safeHandle('backend:playthroughs', async ({ include_trashed } = {}) => {
    const language = typeof getResolvedLanguage === 'function' ? getResolvedLanguage() : 'en'
    const query = new URLSearchParams({
      language,
      include_trashed: include_trashed === false ? 'false' : 'true',
    })
    return await callBackendApiEnvelope(`/api/playthroughs?${query.toString()}`)
  })

  safeHandle('backend:conversations', async ({ save_id } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/conversations`)
  })

  safeHandle('backend:story', async ({ save_id } = {}) => {
    const query = new URLSearchParams(withLanguage())
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/story?${query}`)
  })

  safeHandle('backend:set-story', async ({ save_id, predecessor_save_id, expected_revision } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/story`, {
      method: 'POST', body: JSON.stringify(withLanguage({ predecessor_save_id, expected_revision })),
    })
  })

  safeHandle('backend:create-conversation', async ({ save_id } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/conversations`, { method: 'POST', body: '{}' })
  })

  safeHandle('backend:conversation', async ({ save_id, conversation_id, before_turn_id } = {}) => {
    const query = new URLSearchParams({ limit: '150' })
    if (before_turn_id) query.set('before_turn_id', before_turn_id)
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/conversations/${encodeURIComponent(conversation_id)}?${query}`)
  })

  safeHandle('backend:edit-chapter', async ({ save_id, chapter_number, expected_revision, title, narrative } = {}) => {
    const validChapter = assertValidChapterNumber(chapter_number)
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/chronicle/chapters/${validChapter}`, {
      method: 'PUT', body: JSON.stringify(withLanguage({ expected_revision, title, narrative })),
    })
  })

  safeHandle('backend:undo-chapter', async ({ save_id, chapter_number, expected_revision } = {}) => {
    const validChapter = assertValidChapterNumber(chapter_number)
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/chronicle/chapters/${validChapter}/undo`, {
      method: 'POST', body: JSON.stringify(withLanguage({ expected_revision })),
    })
  })

  safeHandle('backend:cached-chronicle', async ({ save_id } = {}) => {
    const language = typeof getResolvedLanguage === 'function' ? getResolvedLanguage() : 'en'
    const query = new URLSearchParams({ language })
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/chronicle?${query.toString()}`)
  })

  safeHandle('backend:chapter-events', async ({ save_id, chapter_number, expected_chapter_id } = {}) => {
    const saveId = normalizeSaveId(save_id)
    if (!saveId) {
      throw new Error('Invalid save_id')
    }
    const validChapter = assertValidChapterNumber(chapter_number)
    const language = typeof getResolvedLanguage === 'function' ? getResolvedLanguage() : 'en'
    const query = new URLSearchParams({ language })
    if (typeof expected_chapter_id === 'string' && expected_chapter_id.trim()) {
      query.set('expected_chapter_id', expected_chapter_id.trim())
    }
    return await callBackendApiEnvelope(
      `/api/playthroughs/${encodeURIComponent(saveId)}/chronicle/chapters/${validChapter}/events?${query.toString()}`,
    )
  })

  safeHandle('backend:campaign-timeline', async ({ save_id, max_points } = {}) => {
    const saveId = normalizeSaveId(save_id)
    if (!saveId) {
      throw new Error('Invalid save_id')
    }
    const query = new URLSearchParams()
    if (max_points !== undefined && max_points !== null && max_points !== '') {
      const parsed = Number(max_points)
      if (!Number.isInteger(parsed) || parsed < 2 || parsed > 500) {
        throw new Error('Invalid max_points: expected an integer between 2 and 500')
      }
      query.set('max_points', String(parsed))
    }
    const qs = query.toString()
    return await callBackendApiEnvelope(
      `/api/playthroughs/${encodeURIComponent(saveId)}/timeline${qs ? `?${qs}` : ''}`,
    )
  })

  safeHandle('backend:campaign-catchup', async ({ save_id } = {}) => {
    const saveId = normalizeSaveId(save_id)
    if (!saveId) {
      throw new Error('Invalid save_id')
    }
    const language = typeof getResolvedLanguage === 'function' ? getResolvedLanguage() : 'en'
    const query = new URLSearchParams({ language })
    return await callBackendApiEnvelope(
      `/api/playthroughs/${encodeURIComponent(saveId)}/catchup?${query.toString()}`,
    )
  })

  safeHandle('backend:set-playthrough-label', async ({ save_id, display_label } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/label`, {
      method: 'POST',
      body: JSON.stringify({ display_label }),
    })
  })

  safeHandle('backend:trash-playthrough', async ({ save_id } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/trash`, {
      method: 'POST',
    })
  })

  safeHandle('backend:restore-playthrough', async ({ save_id } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/restore`, {
      method: 'POST',
    })
  })

  safeHandle('backend:reset-chronicle', async ({ save_id, expected_revision } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/reset-chronicle`, {
      method: 'POST',
      body: JSON.stringify(withLanguage({ confirm: true, expected_revision })),
    })
  })

  safeHandle('backend:undo-chronicle-reset', async ({ save_id } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/undo-reset`, {
      method: 'POST',
      body: JSON.stringify(withLanguage()),
    })
  })

  safeHandle('backend:delete-playthrough', async ({ save_id } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}?confirm=true`, {
      method: 'DELETE',
    })
  })

  safeHandle('backend:history-storage', async () => {
    return await callBackendApiEnvelope('/api/history/storage')
  })

  safeHandle('backend:session-events', async ({ session_id, limit } = {}) => {
    const hasValidSessionId = (typeof session_id === 'string' && session_id.trim().length > 0)
      || Number.isInteger(session_id)
    if (!hasValidSessionId) {
      throw new Error('Invalid session_id')
    }
    const query = new URLSearchParams()
    if (limit !== undefined && limit !== null && limit !== '') {
      const parsedLimit = Number(limit)
      if (!Number.isInteger(parsedLimit) || parsedLimit < 1) {
        throw new Error('Invalid limit: expected a positive integer')
      }
      query.set('limit', String(parsedLimit))
    }
    const qs = query.toString()
    const url = `/api/sessions/${encodeURIComponent(String(session_id))}/events${qs ? `?${qs}` : ''}`
    return await callBackendApiEnvelope(url)
  })

  safeHandle('backend:recap', async ({ session_id, style, model_routing_mode } = {}) => {
    return await callBackendApiEnvelope('/api/recap', {
      method: 'POST',
      timeoutMs: LLM_REQUEST_TIMEOUT_MS,
      body: JSON.stringify(withLanguage({
        session_id,
        style: style || 'summary',
        model_routing_mode: model_routing_mode || null,
      })),
    })
  })

  safeHandle('backend:chronicle', async ({ session_id, force_refresh, chapter_only, refresh_mode, model_routing_mode } = {}) => {
    return await callBackendApiEnvelope('/api/chronicle', {
      method: 'POST',
      timeoutMs: CHRONICLE_REQUEST_TIMEOUT_MS,
      body: JSON.stringify(withLanguage({
        session_id,
        force_refresh: force_refresh || false,
        chapter_only: chapter_only || false,
        refresh_mode: refresh_mode || 'balanced',
        model_routing_mode: model_routing_mode || null,
      })),
    })
  })

  safeHandle('backend:regenerate-chapter', async ({ session_id, chapter_number, confirm, regeneration_instructions, model_routing_mode, expected_revision } = {}) => {
    const validChapter = assertValidChapterNumber(chapter_number)
    return await callBackendApiEnvelope('/api/chronicle/regenerate-chapter', {
      method: 'POST',
      timeoutMs: LLM_REQUEST_TIMEOUT_MS,
      body: JSON.stringify(withLanguage({
        session_id,
        chapter_number: validChapter,
        expected_revision,
        confirm: confirm || false,
        regeneration_instructions: regeneration_instructions || null,
        model_routing_mode: model_routing_mode || null,
      })),
    })
  })

  safeHandle('backend:end-session', async () => {
    return await callBackendApiEnvelope('/api/end-session', {
      method: 'POST',
    })
  })

  safeHandle('backend:get-chronicle-custom', async (payload) => {
    let rawSaveId
    if (typeof payload === 'string') {
      rawSaveId = payload
    } else if (payload && typeof payload === 'object') {
      rawSaveId = payload.save_id !== undefined ? payload.save_id : payload.saveId
    }
    const saveId = normalizeSaveId(rawSaveId)
    const endpoint = saveId
      ? `/api/chronicle-custom-instructions?save_id=${encodeURIComponent(saveId)}`
      : '/api/chronicle-custom-instructions'
    return await callBackendApiEnvelope(endpoint)
  })

  safeHandle('backend:set-chronicle-custom', async (payload, maybeSaveId) => {
    let customInstructions
    let rawSaveId
    if (typeof payload === 'string') {
      customInstructions = payload
      rawSaveId = maybeSaveId
    } else if (payload && typeof payload === 'object') {
      customInstructions = payload.custom_instructions !== undefined
        ? payload.custom_instructions
        : payload.customInstructions
      rawSaveId = payload.save_id !== undefined ? payload.save_id : payload.saveId
    }
    const saveId = normalizeSaveId(rawSaveId)
    return await callBackendApiEnvelope('/api/chronicle-custom-instructions', {
      method: 'POST',
      body: JSON.stringify({
        custom_instructions: customInstructions,
        ...(saveId ? { save_id: saveId } : {}),
      }),
    })
  })

  safeHandle('backend:get-session-advisor-custom', async () => {
    return await callBackendApiEnvelope('/api/session-advisor-custom')
  })

  safeHandle('backend:set-session-advisor-custom', async (payload, maybeSaveId) => {
    let customInstructions
    let rawSaveId
    if (typeof payload === 'string') {
      customInstructions = payload
      rawSaveId = maybeSaveId
    } else if (payload && typeof payload === 'object') {
      customInstructions = payload.custom_instructions !== undefined
        ? payload.custom_instructions
        : payload.customInstructions
      rawSaveId = payload.save_id !== undefined ? payload.save_id : payload.saveId
    }
    const saveId = normalizeSaveId(rawSaveId)
    return await callBackendApiEnvelope('/api/session-advisor-custom', {
      method: 'POST',
      body: JSON.stringify({
        custom_instructions: customInstructions,
        ...(saveId ? { save_id: saveId } : {}),
      }),
    })
  })
}

module.exports = {
  registerBackendIpcHandlers,
}
