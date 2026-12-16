import { useState } from 'react'

import { Button } from '@/components/ui/button'
import { Codicon } from '@/components/ui/codicon'
import { Input } from '@/components/ui/input'
import { useI18n } from '@/i18n'
import { requestForOwnedSession } from '@/store/session-states'
import { canOpenSessionWindow, openSessionInNewWindow } from '@/store/windows'

interface SubagentControlsProps {
  childSessionId?: string
  parentSessionId?: null | string
  sessionId: string
  subagentId: string
  text: string
  setText: (text: string) => void
}

export function SubagentControls({
  childSessionId,
  parentSessionId,
  sessionId,
  subagentId,
  text,
  setText
}: SubagentControlsProps) {
  const { t } = useI18n()
  const [pending, setPending] = useState(false)
  const [feedback, setFeedback] = useState('')
  const [failed, setFailed] = useState(false)

  const send = async (action: 'steer' | 'interrupt') => {
    setPending(true)
    setFeedback('')
    setFailed(false)

    try {
      // Unlike global chrome, a child control must NEVER fall back to whichever
      // gateway happens to be active, even on a legacy unbound session.
      const result = await requestForOwnedSession<{ found?: boolean; status?: string }>(
        sessionId,
        async () => {
          throw new Error(t.agents.requestRejected)
        },
        `subagent.${action}`,
        { session_id: sessionId, subagent_id: subagentId, ...(action === 'steer' ? { text: text.trim() } : {}) }
      )

      if (action === 'steer' ? result.status !== 'queued' : !result.found) {
        throw new Error(t.agents.requestRejected)
      }

      setFeedback(action === 'steer' ? t.agents.steerQueued : t.agents.stopRequested)

      if (action === 'steer') {
        setText('')
      }
    } catch {
      setFailed(true)
      setFeedback(t.agents.requestRejected)
    } finally {
      setPending(false)
    }
  }

  return (
    <form
      className="grid gap-1 pb-3"
      onKeyDown={event => event.stopPropagation()}
      onSubmit={event => {
        event.preventDefault()
        event.stopPropagation()

        if (text.trim() && !pending) {
          void send('steer')
        }
      }}
    >
      <div className="flex min-w-0 items-center gap-1">
        <Input
          aria-label={t.agents.steerPlaceholder}
          disabled={pending}
          onChange={event => setText(event.target.value)}
          placeholder={t.agents.steerPlaceholder}
          value={text}
        />
        <Button disabled={pending || !text.trim()} size="xs" type="submit" variant="secondary">
          {t.agents.steer}
        </Button>
        <Button disabled={pending} onClick={() => void send('interrupt')} size="xs" type="button" variant="text">
          {t.statusStack.stop}
        </Button>
        {childSessionId && canOpenSessionWindow() && (
          <Button
            aria-label={t.sidebar.row.newWindow}
            onClick={() =>
              void openSessionInNewWindow(childSessionId, {
                parentSessionId: parentSessionId ?? sessionId,
                watch: true
              })
            }
            size="xs"
            title={t.sidebar.row.newWindow}
            type="button"
            variant="text"
          >
            <Codicon name="link-external" size="0.75rem" />
          </Button>
        )}
      </div>
      {feedback && (
        <p className="text-xs text-(--ui-text-secondary)" role={failed ? 'alert' : 'status'}>
          {feedback}
        </p>
      )}
    </form>
  )
}
