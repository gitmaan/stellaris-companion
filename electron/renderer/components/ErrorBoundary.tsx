import React from 'react'
import i18n from '../i18n'

type ErrorBoundaryProps = {
  children: React.ReactNode
  onError?: (error: Error) => void
  onReport?: (error: Error) => void
  resetKey?: string | number
  inline?: boolean
}

type ErrorBoundaryState = {
  hasError: boolean
  errorMessage?: string
  errorStack?: string
  lastError?: Error
}

class ErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props)
    this.state = { hasError: false }
  }

  static getDerivedStateFromError(error: unknown): ErrorBoundaryState {
    if (error instanceof Error) {
      return { hasError: true, errorMessage: error.message, errorStack: error.stack, lastError: error }
    }
    return { hasError: true, errorMessage: String(error) }
  }

  componentDidUpdate(prevProps: ErrorBoundaryProps) {
    if (this.state.hasError && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ hasError: false, errorMessage: undefined, errorStack: undefined, lastError: undefined })
    }
  }

  componentDidCatch(error: unknown) {
    console.error('Renderer error:', error)
    // Notify parent for toast prompt
    if (error instanceof Error && this.props.onError) {
      this.props.onError(error)
    }
  }

  handleReset = () => {
    this.setState({ hasError: false, errorMessage: undefined, errorStack: undefined, lastError: undefined })
  }

  handleReload = () => {
    window.location.reload()
  }

  handleReport = () => {
    if (!this.props.onReport) return
    const err = this.state.lastError ?? new Error(this.state.errorMessage || i18n.t('recovery.somethingWentWrong'))
    this.props.onReport(err)
  }

  render() {
    if (!this.state.hasError) {
      return this.props.children
    }

    return (
      <div className={this.props.inline ? 'p-6 font-sans bg-bg-primary h-full overflow-y-auto' : 'p-6 font-sans bg-bg-primary min-h-screen'}>
        <div className="max-w-lg mx-auto pt-12">
          {/* Header */}
          <div className="flex items-center gap-3 mb-4">
            <span className="text-accent-red text-2xl">⚠</span>
            <h2 className="text-xl text-accent-red font-semibold">{i18n.t('recovery.title')}</h2>
          </div>

          <p className="text-text-secondary mb-6">
            {i18n.t('recovery.description')}
          </p>

          {/* Action buttons */}
          <div className="flex flex-wrap gap-3 mb-6">
            {this.props.inline && (
              <button
                type="button"
                onClick={this.handleReset}
                className="px-5 py-2.5 border border-accent-cyan/50 rounded text-accent-cyan hover:bg-accent-cyan/20 transition-colors font-medium"
              >
                {i18n.t('recovery.tryAgain')}
              </button>
            )}
            <button
              type="button"
              onClick={this.handleReload}
              className="px-5 py-2.5 border border-accent-cyan/50 rounded text-accent-cyan hover:bg-accent-cyan/20 transition-colors font-medium"
            >
              {i18n.t('recovery.reload')}
            </button>
            {this.props.onReport && (
              <button
                type="button"
                onClick={this.handleReport}
                className="px-5 py-2.5 border border-border rounded text-text-secondary hover:text-text-primary hover:border-accent-cyan/40 transition-colors font-medium"
              >
                {i18n.t('common.reportIssue')}
              </button>
            )}
          </div>

          {/* Error details */}
          {this.state.errorMessage && (
            <div className="stellaris-panel rounded-lg p-4">
              <div className="text-xs text-text-secondary uppercase tracking-wider mb-2">
                {i18n.t('recovery.details')}
              </div>
              <pre className="text-xs text-text-secondary font-mono whitespace-pre-wrap overflow-auto max-h-[200px]">
                {this.state.errorMessage}
                {this.state.errorStack ? `\n\n${this.state.errorStack}` : ''}
              </pre>
            </div>
          )}
        </div>
      </div>
    )
  }
}

export default ErrorBoundary
