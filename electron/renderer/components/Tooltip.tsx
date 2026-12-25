import { useState, useRef, useEffect, useLayoutEffect, ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { motion, AnimatePresence } from 'framer-motion'
import { motionTiming } from '../lib/motion'

interface TooltipProps {
  content: ReactNode
  children: ReactNode
  position?: 'top' | 'bottom' | 'left' | 'right'
  delay?: number
}

const VIEWPORT_MARGIN = 8
const TOOLTIP_OFFSET = 8

/**
 * Stellaris-styled tooltip component
 * Appears on hover with a subtle animation and cyan glow
 */
function Tooltip({ content, children, position = 'top', delay = 100 }: TooltipProps) {
  const [isVisible, setIsVisible] = useState(false)
  const [style, setStyle] = useState<React.CSSProperties>({})
  const triggerRef = useRef<HTMLSpanElement>(null)
  const tooltipRef = useRef<HTMLDivElement>(null)
  const timeoutRef = useRef<ReturnType<typeof setTimeout>>()

  const showTooltip = () => {
    if (timeoutRef.current) clearTimeout(timeoutRef.current)
    timeoutRef.current = setTimeout(() => {
      if (triggerRef.current) {
        const rect = triggerRef.current.getBoundingClientRect()
        setStyle(calculateStyle(rect, position))
        setIsVisible(true)
      }
    }, delay)
  }

  const hideTooltip = () => {
    if (timeoutRef.current) {
      clearTimeout(timeoutRef.current)
    }
    setIsVisible(false)
  }

  useLayoutEffect(() => {
    if (!isVisible || !triggerRef.current || !tooltipRef.current) return
    const triggerRect = triggerRef.current.getBoundingClientRect()
    const tooltipRect = tooltipRef.current.getBoundingClientRect()
    setStyle(calculateClampedStyle(triggerRect, tooltipRect, position))
  }, [isVisible, position, content])

  useEffect(() => {
    return () => {
      if (timeoutRef.current) {
        clearTimeout(timeoutRef.current)
      }
    }
  }, [])

  return (
    <>
      <span
        ref={triggerRef}
        onMouseEnter={showTooltip}
        onMouseLeave={hideTooltip}
        // Closing a dialog with the mouse returns focus here without the pointer.
        onFocusCapture={event => { if (event.target.matches(':focus-visible')) showTooltip() }}
        onBlurCapture={hideTooltip}
        className="inline-flex"
      >
        {children}
      </span>
      {createPortal(
        <AnimatePresence>
          {isVisible && (
            <motion.div
              ref={tooltipRef}
              role="tooltip"
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              transition={{ duration: motionTiming.feedback }}
              className="fixed z-[9999] pointer-events-none"
              style={style}
            >
              <div className="relative px-3 py-2 text-xs leading-relaxed text-text-primary bg-bg-tertiary border border-accent-cyan/40 rounded shadow-lg"
                style={{
                  boxShadow: '0 0 10px rgb(var(--color-accent-cyan) / 0.2), 0 4px 12px rgb(0 0 0 / 0.4)',
                  maxWidth: '200px',
                }}
              >
                {/* Corner accents */}
                <div className="absolute top-0 left-0 w-2 h-2 border-l border-t border-accent-cyan/60" />
                <div className="absolute top-0 right-0 w-2 h-2 border-r border-t border-accent-cyan/60" />
                <div className="absolute bottom-0 left-0 w-2 h-2 border-l border-b border-accent-cyan/60" />
                <div className="absolute bottom-0 right-0 w-2 h-2 border-r border-b border-accent-cyan/60" />

                {content}
              </div>
            </motion.div>
          )}
        </AnimatePresence>,
        document.body
      )}
    </>
  )
}

function clamp(value: number, min: number, max: number): number {
  if (max < min) return min
  return Math.min(Math.max(value, min), max)
}

function calculateClampedStyle(
  triggerRect: DOMRect,
  tooltipRect: DOMRect,
  position: 'top' | 'bottom' | 'left' | 'right',
): React.CSSProperties {
  const viewportWidth = window.innerWidth
  const viewportHeight = window.innerHeight
  const width = tooltipRect.width
  const height = tooltipRect.height

  let left = triggerRect.left + triggerRect.width / 2 - width / 2
  let top = triggerRect.top - TOOLTIP_OFFSET - height

  switch (position) {
    case 'top':
      top = triggerRect.top - TOOLTIP_OFFSET - height
      if (top < VIEWPORT_MARGIN) {
        top = triggerRect.bottom + TOOLTIP_OFFSET
      }
      left = triggerRect.left + triggerRect.width / 2 - width / 2
      break
    case 'bottom':
      top = triggerRect.bottom + TOOLTIP_OFFSET
      if (top + height > viewportHeight - VIEWPORT_MARGIN) {
        top = triggerRect.top - TOOLTIP_OFFSET - height
      }
      left = triggerRect.left + triggerRect.width / 2 - width / 2
      break
    case 'left':
      left = triggerRect.left - TOOLTIP_OFFSET - width
      if (left < VIEWPORT_MARGIN) {
        left = triggerRect.right + TOOLTIP_OFFSET
      }
      top = triggerRect.top + triggerRect.height / 2 - height / 2
      break
    case 'right':
      left = triggerRect.right + TOOLTIP_OFFSET
      if (left + width > viewportWidth - VIEWPORT_MARGIN) {
        left = triggerRect.left - TOOLTIP_OFFSET - width
      }
      top = triggerRect.top + triggerRect.height / 2 - height / 2
      break
  }

  return {
    left: clamp(left, VIEWPORT_MARGIN, viewportWidth - width - VIEWPORT_MARGIN),
    top: clamp(top, VIEWPORT_MARGIN, viewportHeight - height - VIEWPORT_MARGIN),
  }
}

function calculateStyle(
  rect: DOMRect,
  position: 'top' | 'bottom' | 'left' | 'right'
): React.CSSProperties {
  const viewportWidth = window.innerWidth
  const viewportHeight = window.innerHeight
  const estimatedWidth = Math.min(200, viewportWidth - VIEWPORT_MARGIN * 2)
  const estimatedHeight = 40

  switch (position) {
    case 'top':
      return {
        left: clamp(rect.left + rect.width / 2, VIEWPORT_MARGIN + estimatedWidth / 2, viewportWidth - VIEWPORT_MARGIN - estimatedWidth / 2),
        top: clamp(rect.top - TOOLTIP_OFFSET, VIEWPORT_MARGIN + estimatedHeight, viewportHeight - VIEWPORT_MARGIN),
        transform: 'translate(-50%, -100%)',
      }
    case 'bottom':
      return {
        left: clamp(rect.left + rect.width / 2, VIEWPORT_MARGIN + estimatedWidth / 2, viewportWidth - VIEWPORT_MARGIN - estimatedWidth / 2),
        top: clamp(rect.bottom + TOOLTIP_OFFSET, VIEWPORT_MARGIN, viewportHeight - VIEWPORT_MARGIN - estimatedHeight),
        transform: 'translate(-50%, 0)',
      }
    case 'left':
      return {
        right: clamp(viewportWidth - rect.left + TOOLTIP_OFFSET, VIEWPORT_MARGIN, viewportWidth - VIEWPORT_MARGIN - estimatedWidth),
        top: clamp(rect.top + rect.height / 2, VIEWPORT_MARGIN + estimatedHeight / 2, viewportHeight - VIEWPORT_MARGIN - estimatedHeight / 2),
        transform: 'translateY(-50%)',
      }
    case 'right':
      return {
        left: clamp(rect.right + TOOLTIP_OFFSET, VIEWPORT_MARGIN, viewportWidth - VIEWPORT_MARGIN - estimatedWidth),
        top: clamp(rect.top + rect.height / 2, VIEWPORT_MARGIN + estimatedHeight / 2, viewportHeight - VIEWPORT_MARGIN - estimatedHeight / 2),
        transform: 'translateY(-50%)',
      }
  }
}

export default Tooltip
