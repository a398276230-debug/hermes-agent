import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { type SessionView, SessionViewProvider } from '@/app/chat/session-view'
import { I18nProvider } from '@/i18n/context'
import type { ChatMessage } from '@/lib/chat-messages'
import * as gateway from '@/store/gateway'
import { _resetSessionOwnerHintsForTests, $activeSessionId, setSessionOwnerHint } from '@/store/session'
import * as windows from '@/store/windows'
import { $subagentsBySession, clearSessionSubagents, upsertSubagent } from '@/store/subagents'

import { _resetSettledSubagentTranscriptCacheForTests, DelegateTool } from './delegate'

const SESSION = 'sess-delegate-test'

function view(): SessionView {
  return {
    kind: 'primary',
    $runtimeId: atom<string | null>(SESSION),
    $storedId: atom<string | null>(null),
    $transcriptStoredId: atom<string | null>(null),
    $messages: atom<ChatMessage[]>([]),
    $busy: atom(false),
    $awaitingResponse: atom(false),
    $messagesEmpty: atom(true),
    $lastVisibleIsUser: atom(false),
    $turnStartedAt: atom<null | number>(null),
    $cwd: atom(''),
    $model: atom(''),
    $provider: atom(''),
    $fast: atom(false),
    $reasoningEffort: atom(''),
    $reasoningEffortPending: atom(false),
    $reasoningEffortWire: atom('')
  } satisfies SessionView
}

function renderCard() {
  return render(
    <I18nProvider configClient={null} initialLocale="en">
      <SessionViewProvider value={view()}>
        <DelegateTool
          args={{ tasks: [{ goal: 'Inspect the delegate card' }] }}
          result={undefined}
          toolCallId="call-1"
        />
      </SessionViewProvider>
    </I18nProvider>
  )
}

afterEach(() => {
  cleanup()
  clearSessionSubagents(SESSION)
  $subagentsBySession.set({})
  $activeSessionId.set(null)
  _resetSessionOwnerHintsForTests()
  _resetSettledSubagentTranscriptCacheForTests()
  vi.restoreAllMocks()
})

describe('delegate card fade', () => {
  // Scaffold opacity opens a stacking context. The activity ticker is a
  // transformed reel clipped to one line; when the mark sat on the wrapper
  // around both, the reel's clip degraded and every old activity line painted
  // through the current one (#105579). The mark belongs on the goal row; the
  // ticker stays outside it.
  it('does not put the activity ticker inside a scaffold fade', () => {
    $activeSessionId.set(SESSION)
    upsertSubagent(
      SESSION,
      {
        goal: 'Inspect the delegate card',
        status: 'running',
        subagent_id: 'delegate-tool:call-1:0',
        task_index: 0,
        text: 'Thinking about the card'
      },
      true,
      'subagent.thinking'
    )
    upsertSubagent(
      SESSION,
      {
        subagent_id: 'delegate-tool:call-1:0',
        task_index: 0,
        tool_name: 'terminal',
        tool_preview: 'git status'
      },
      false,
      'subagent.tool'
    )

    const { container } = renderCard()
    const ticker = container.querySelector('[data-tool-ticker]')
    const marked = container.querySelector('[data-conversation-scaffold]')

    expect(ticker).not.toBeNull()
    expect(marked).not.toBeNull()
    expect(ticker?.closest('[data-conversation-scaffold]')).toBeNull()
    // The card wrapper itself carries no mark — the fade is per surface, never
    // on a container (styles.css invariant).
    expect(container.querySelector('[data-delegate-card]')?.hasAttribute('data-conversation-scaffold')).toBe(false)
  })

  it('constrains the delegate card, row grid, and live ticker to a single column track', () => {
    $activeSessionId.set(SESSION)
    upsertSubagent(
      SESSION,
      {
        goal: 'Inspect the delegate card',
        status: 'running',
        subagent_id: 'delegate-tool:call-1:0',
        task_index: 0,
        text: 'Running checks'
      },
      true,
      'subagent.thinking'
    )

    const { container } = renderCard()
    const card = container.querySelector('[data-delegate-card]')
    const row = card?.firstElementChild
    const ticker = container.querySelector('[data-tool-ticker]')

    expect(card?.classList.contains('grid-cols-1')).toBe(true)
    expect(row?.classList.contains('grid-cols-1')).toBe(true)
    expect(ticker?.classList.contains('min-w-0')).toBe(true)
  })
})

// HADESK-597: the sweeping highlight on the activity line competed with the
// spinner beside the command that is actually running, and a second looping
// spinner on the card made several rows compete for the eye at once.
describe('delegate card animation budget', () => {
  it('keeps the live activity line steady and holds the status glyph still', () => {
    $activeSessionId.set(SESSION)
    upsertSubagent(
      SESSION,
      {
        goal: 'Inspect the delegate card',
        status: 'running',
        subagent_id: 'delegate-tool:call-1:0',
        task_index: 0,
        text: 'Running checks'
      },
      true,
      'subagent.thinking'
    )

    const { container } = renderCard()

    // The activity text reports progress by changing, not by sweeping.
    expect(container.querySelector('.shimmer')).toBeNull()
    expect(container.querySelector('[data-tool-ticker]')?.textContent).toBe('Running checks')
    // No looping glyph: the running command owns the only spinner on screen.
    expect(container.querySelector('.glyph-spinner')).toBeNull()
  })
})

describe('background dispatched delegate card transcript resolution', () => {
  it('resolves child_session_id via session.transcript, settles dispatched status, and opens watch window on click', async () => {
    $activeSessionId.set(SESSION)
    setSessionOwnerHint(SESSION, { connectionId: 'local-owner', profile: 'default' })
    const request = vi.spyOn(gateway, 'requestGatewayForAgent').mockResolvedValue({
      available: true,
      child_session_id: '20261216_112740_153384',
      rows: [],
      running: false,
      subagent_id: 'sa-0-9e56b2ee'
    })
    const openSpy = vi.spyOn(windows, 'openSessionInNewWindow').mockResolvedValue()

    const customView = view()
    customView.$storedId.set('qq_private_3054039169_20261216_#02')

    render(
      <I18nProvider configClient={null} initialLocale="en">
        <SessionViewProvider value={customView}>
          <DelegateTool
            args={{ goal: '测试子代理后台回传', mode: 'background' }}
            result={{
              delegation_id: 'deleg_466f34b3',
              goals: ['测试子代理后台回传'],
              mode: 'background',
              status: 'dispatched',
              subagent_ids: ['sa-0-9e56b2ee']
            }}
            toolCallId="call-bg-1"
          />
        </SessionViewProvider>
      </I18nProvider>
    )

    await waitFor(() =>
      expect(request).toHaveBeenCalledWith('local-owner', 'default', 'session.transcript', {
        limit: 1,
        session_id: SESSION,
        subagent_id: 'sa-0-9e56b2ee'
      })
    )

    const button = await waitFor(() => {
      const btn = screen.getByRole('button', { name: '测试子代理后台回传' }) as HTMLButtonElement
      expect(btn.disabled).toBe(false)
      return btn
    })
    expect(screen.getByLabelText('Done')).toBeTruthy()

    fireEvent.click(button)
    expect(openSpy).toHaveBeenCalledWith('20261216_112740_153384', {
      parentSessionId: 'qq_private_3054039169_20261216_#02',
      watch: true
    })
  })
})
