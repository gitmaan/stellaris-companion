import { useEffect, useRef, useState } from 'react'
import type { ChronicleDraft, ChronicleResponse } from './useBackend'

const READ_INTERVAL_MS = 500
const NONE: ChronicleDraft[] = []

/**
 * Follow the text of a running Chronicle request through the cached read.
 * Drafts belong to one reader scope and disappear as soon as the request ends.
 */
export function useChronicleDrafts({ scope, saveId, writing, isVisible, read, onRead }: {
  scope: string
  saveId: string | null
  writing: boolean
  isVisible: () => boolean
  read: (saveId: string) => Promise<{ data: ChronicleResponse | null }>
  onRead: (archive: ChronicleResponse) => void
}): ChronicleDraft[] {
  const [state, setState] = useState({ scope, drafts: NONE })
  const latest = useRef({ isVisible, onRead })
  latest.current = { isVisible, onRead }

  useEffect(() => {
    if (!writing || !saveId) return
    let stopped = false
    let timer: ReturnType<typeof setTimeout>
    const follow = async () => {
      if (latest.current.isVisible()) {
        const { data } = await read(saveId)
        if (stopped) return
        if (data) {
          const drafts = data.drafts?.length ? data.drafts : NONE
          setState(previous => (previous.scope === scope && previous.drafts === drafts ? previous : { scope, drafts }))
          latest.current.onRead(data)
        }
      }
      timer = setTimeout(follow, READ_INTERVAL_MS)
    }
    timer = setTimeout(follow, READ_INTERVAL_MS)
    return () => {
      stopped = true
      clearTimeout(timer)
      setState({ scope, drafts: NONE })
    }
  }, [read, saveId, scope, writing])

  return writing && state.scope === scope ? state.drafts : NONE
}
