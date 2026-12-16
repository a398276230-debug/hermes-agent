import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import * as gateway from '@/store/gateway'
import * as windows from '@/store/windows'
import { _resetSessionOwnerHintsForTests, setSessionOwnerHint } from '@/store/session'
import { $subagentsBySession, upsertSubagent } from '@/store/subagents'

import { SubagentSection } from './subagent-section'

vi.stubGlobal(
  'ResizeObserver',
  class {
    disconnect() {}
    observe() {}
    unobserve() {}
  }
)
Element.prototype.animate = vi.fn(() => ({ cancel() {} }) as Animation)
afterEach(() => {
  cleanup()
  $subagentsBySession.set({})
  _resetSessionOwnerHintsForTests()
  vi.restoreAllMocks()
})

it('sends steer and stop to the child parent owner, never the active gateway or child transcript', async () => {
  const request = vi.spyOn(gateway, 'requestGatewayForAgent').mockResolvedValue({ status: 'queued', found: true })
  setSessionOwnerHint('parent', { connectionId: 'remote-owner', profile: 'research' })
  upsertSubagent('parent', { subagent_id: 'worker', child_session_id: 'child-transcript', goal: 'Owned work' })
  render(<SubagentSection sessionId="parent" />)
  fireEvent.click(screen.getByRole('button', { name: /1 Subagent/ }))
  fireEvent.click(screen.getByRole('button', { name: /Owned work/ }))
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Check the negative control' } })
  fireEvent.click(screen.getByRole('button', { name: 'Steer' }))
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith('remote-owner', 'research', 'subagent.steer', {
      session_id: 'parent',
      subagent_id: 'worker',
      text: 'Check the negative control'
    })
  )
  expect(screen.getByText('Queued for the next checkpoint')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Stop' }))
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith('remote-owner', 'research', 'subagent.interrupt', {
      session_id: 'parent',
      subagent_id: 'worker'
    })
  )
  expect($subagentsBySession.get().parent?.[0]?.status).toBe('running')
})

it('keeps rejected steer text and does not retarget when the owner is unknown', async () => {
  const request = vi.spyOn(gateway, 'requestGatewayForAgent').mockResolvedValue({ status: 'rejected' })
  upsertSubagent('unknown', { subagent_id: 'worker', goal: 'Unbound work' })
  render(<SubagentSection sessionId="unknown" />)
  fireEvent.click(screen.getByRole('button', { name: /1 Subagent/ }))
  fireEvent.click(screen.getByRole('button', { name: /Unbound work/ }))
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Keep this instruction' } })
  fireEvent.click(screen.getByRole('button', { name: 'Steer' }))
  await waitFor(() => expect(screen.getByRole('alert')).toBeTruthy())
  expect(request).not.toHaveBeenCalled()
  expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('Keep this instruction')
})

it('opens controls/transcript from a seeded roster row and pops out the child watch window', async () => {
  const request = vi.spyOn(gateway, 'requestGatewayForAgent').mockResolvedValue({
    available: true,
    subagent_id: 'sa-seed-1',
    text: 'seed tail output',
    truncated: false
  })
  vi.spyOn(windows, 'canOpenSessionWindow').mockReturnValue(true)
  const openSpy = vi.spyOn(windows, 'openSessionInNewWindow').mockResolvedValue()
  setSessionOwnerHint('parent-rt', { connectionId: 'remote-owner', profile: 'default' })

  const view = render(
    <SubagentSection
      durableId="qq_parent_sid"
      seedCount={1}
      seedTasks={[{ goal: 'Seeded background worker', id: 'sa-seed-1', startedAt: 1700000000000, status: 'running' }]}
      sessionId="parent-rt"
    />
  )

  fireEvent.click(screen.getByRole('button', { name: /1 Subagent/ }))
  fireEvent.click(screen.getByRole('button', { name: /Seeded background worker/ }))
  expect(view.container.querySelector('[data-slot="composer-subagent-detail"]')).toBeTruthy()
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith('remote-owner', 'default', 'subagent.tail', {
      session_id: 'parent-rt',
      subagent_id: 'sa-seed-1'
    })
  )

  upsertSubagent('parent-rt', {
    child_session_id: 'child-watch-sid',
    goal: 'Seeded background worker',
    status: 'running',
    subagent_id: 'sa-seed-1'
  })
  const popout = await waitFor(() => screen.getByRole('button', { name: /New window/i }))
  fireEvent.click(popout)
  expect(openSpy).toHaveBeenCalledWith('child-watch-sid', {
    parentSessionId: 'qq_parent_sid',
    watch: true
  })
})
