// @vitest-environment jsdom
import { act, useLayoutEffect } from "react";
import { createRoot, type Root } from "react-dom/client";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AppShellContext } from "@/contexts/app-shell-context";
import { PageHeaderProvider } from "@/contexts/PageHeaderProvider";
import { ProfileProvider } from "@/contexts/ProfileProvider";
import { SystemActionsProvider } from "@/contexts/SystemActions";
import { usePageHeader } from "@/contexts/usePageHeader";
import { I18nProvider } from "@/i18n";
import SessionsPage from "./SessionsPage";

const authedFetch = vi.hoisted(() => vi.fn());
const apiMocks = vi.hoisted(() => ({
  getSessions: vi.fn(),
  getSessionMessages: vi.fn(),
  getEmptySessionsCount: vi.fn(),
  getStatus: vi.fn(),
  searchSessions: vi.fn(),
  importSessions: vi.fn(),
  exportSessionUrl: vi.fn(),
  renameSession: vi.fn(),
  pruneSessions: vi.fn(),
  deleteSession: vi.fn(),
  deleteEmptySessions: vi.fn(),
  bulkDeleteSessions: vi.fn(),
  getProfiles: vi.fn(),
  getActiveProfile: vi.fn(),
  getSessionStats: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  api: apiMocks,
  authedFetch,
  // ProfileProvider mirrors its selection into the api module.
  setManagementProfile: vi.fn(),
  getManagementProfile: vi.fn(() => ""),
}));
vi.mock("@/components/PlatformsCard", () => ({ PlatformsCard: () => null }));
vi.mock("@/components/Markdown", () => ({
  Markdown: ({ content }: { content: string }) => <div data-testid="markdown">{content}</div>,
}));

let container: HTMLDivElement;
let root: Root;
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

async function waitFor(cond: () => boolean, timeoutMs = 5000) {
  const start = Date.now();
  while (!cond()) {
    if (Date.now() - start > timeoutMs) throw new Error("waitFor: condition never became true");
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
  }
}

function click(el: Element | null) {
  if (!el) throw new Error("element not rendered");
  el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
}

const button = (label: string) => document.querySelector(`button[aria-label="${label}"]`);

/**
 * The clickable body of a session row. In the master-detail layout that click
 * means "show this transcript in the main pane" (it used to expand an
 * accordion), so every navigation gesture in these tests goes through here.
 */
function rowHeaders(): Element[] {
  const headers: Element[] = [];
  for (const btn of document.querySelectorAll('button[aria-label="Delete session"]')) {
    const header = btn.closest("div.cursor-pointer");
    if (header && !headers.includes(header)) headers.push(header);
  }
  return headers;
}

async function selectRow(index = 0) {
  await act(async () => click(rowHeaders()[index] ?? null));
}

/** Report the narrow breakpoint (below lg) so the drawer path is exercised. */
function stubNarrowViewport() {
  vi.stubGlobal("matchMedia", (query: string) => ({
    addEventListener() {},
    matches: query.includes("max-width"),
    media: query,
    removeEventListener() {},
  }));
}

async function renderSessionsPage(
  rows: Record<string, unknown>[],
  {
    rowActionsVisible = true,
    ready,
    shell,
  }: {
    rowActionsVisible?: boolean;
    /** Wait for this before handing the tree to the test (empty lists have no
     *  rows and no pane to wait for). */
    ready?: () => boolean;
    /** Supply the app frame's shell value; omit to exercise the no-op default. */
    shell?: { immersive: boolean; setImmersive: (v: boolean) => void; openNavigation: () => void };
  } = {},
) {
  // Page list uses limit 20; the overview tab's recent-cards fetch uses 50 —
  // keep the overview empty so the list view (with row actions) renders.
  apiMocks.getSessions.mockImplementation(async (limit: number) => ({
    sessions: limit >= 50 ? [] : rows,
    total: limit >= 50 ? 0 : rows.length,
    limit,
    offset: 0,
  }));
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  const page = (
    <PageHeaderProvider pluginTabs={[]}>
      <SessionsPage />
    </PageHeaderProvider>
  );
  await act(async () =>
    root.render(
      <I18nProvider>
        <MemoryRouter>
          <SystemActionsProvider>
            <ProfileProvider>
              {shell ? (
                <AppShellContext.Provider value={shell}>{page}</AppShellContext.Provider>
              ) : (
                page
              )}
            </ProfileProvider>
          </SystemActionsProvider>
        </MemoryRouter>
      </I18nProvider>,
    ),
  );
  if (ready) {
    await waitFor(ready);
  } else if (rowActionsVisible) {
    await waitFor(() => Boolean(button("Delete session")));
  } else {
    // Below lg the rows live in the drawer, which starts closed.
    await waitFor(() => Boolean(button("Session list")));
  }
}

beforeEach(() => {
  for (const fn of Object.values(apiMocks)) fn.mockReset();
  apiMocks.getStatus.mockResolvedValue({});
  apiMocks.getEmptySessionsCount.mockResolvedValue({ count: 0 });
  apiMocks.getProfiles.mockResolvedValue({ profiles: [] });
  // active === current keeps the management profile "" — the precondition
  // under which an unstamped request hits the process's own store.
  apiMocks.getActiveProfile.mockResolvedValue({ current: "default", active: "default" });
  apiMocks.getSessionStats.mockResolvedValue({ by_source: {} });
  apiMocks.getSessionMessages.mockResolvedValue({ messages: [] });
  apiMocks.deleteSession.mockResolvedValue({ ok: true });
  apiMocks.renameSession.mockResolvedValue({ ok: true, title: "Renamed" });
  apiMocks.exportSessionUrl.mockReturnValue("/api/sessions/x/export");
  authedFetch.mockReset().mockResolvedValue(new Response(null, { status: 500 }));
  vi.stubGlobal("ResizeObserver", class { disconnect() {} observe() {} unobserve() {} });
  // gsap ticks through rAF; a synchronous callback recurses to death.
  vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => setTimeout(() => cb(0), 0) as unknown as number);
  vi.stubGlobal("cancelAnimationFrame", (id: number) => clearTimeout(id));
  // jsdom has no layout engine, so the transcript's "jump to the first search
  // hit" / "open at the newest turn" effects would throw on scrollIntoView.
  Element.prototype.scrollIntoView = vi.fn();
  vi.stubGlobal("matchMedia", () => ({ addEventListener() {}, matches: false, media: "", removeEventListener() {} }));
  sessionStorage.clear();
});

afterEach(async () => {
  await act(async () => root?.unmount());
  container?.remove();
  vi.unstubAllGlobals();
});

const sessionRow = (
  id: string,
  profile: string,
  overrides: Record<string, unknown> = {},
) => ({
  id,
  profile,
  source: "cli",
  model: null,
  title: id,
  started_at: 1,
  ended_at: null,
  last_active: 1,
  is_active: false,
  message_count: 2,
  tool_call_count: 0,
  input_tokens: 1,
  output_tokens: 1,
  preview: id,
  ...overrides,
});

describe("SessionsPage per-row profile routing (#99387)", () => {
  it("sends every per-row request to the row's owning profile, not the management default", async () => {
    await renderSessionsPage([sessionRow("sid-guanli", "guanli", { title: "Managed" })]);

    // select → transcript read
    await selectRow();
    await waitFor(() => apiMocks.getSessionMessages.mock.calls.length > 0);
    expect(apiMocks.getSessionMessages).toHaveBeenCalledWith("sid-guanli", "guanli");

    await act(async () => click(button("Export session")));
    expect(apiMocks.exportSessionUrl).toHaveBeenCalledWith("sid-guanli", "guanli");

    await act(async () => click(button("Rename session")));
    const input = document.querySelector<HTMLInputElement>('input[placeholder="Session title"]');
    if (!input) throw new Error("rename input not rendered");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "Renamed");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => click(button("Save title")));
    expect(apiMocks.renameSession).toHaveBeenCalledWith("sid-guanli", "Renamed", "guanli");

    await act(async () => click(button("Delete session")));
    await waitFor(() => Boolean(document.querySelector('[role="alertdialog"]')));
    const confirm = Array.from(document.querySelectorAll('[role="alertdialog"] button')).find(
      (b) => b.textContent?.trim() === "Delete",
    );
    await act(async () => click(confirm ?? null));
    expect(apiMocks.deleteSession).toHaveBeenCalledWith("sid-guanli", "guanli");
  });

  it("routes a search result through the profile stamped on that result", async () => {
    apiMocks.searchSessions.mockResolvedValue({
      results: [
        { ...sessionRow("sid-worker", "worker", { title: "Search hit" }), session_id: "sid-worker",
          snippet: "found", role: "user", session_started: 1 },
      ],
    });
    await renderSessionsPage([sessionRow("sid-default", "default", { title: "Listed" })]);

    const search = document.querySelector<HTMLInputElement>('input[placeholder]');
    if (!search) throw new Error("search input not rendered");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(search, "found");
      search.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await waitFor(() => document.body.textContent?.includes("Search hit") === true);

    await act(async () => click(button("Delete session")));
    await waitFor(() => Boolean(document.querySelector('[role="alertdialog"]')));
    const confirm = Array.from(document.querySelectorAll('[role="alertdialog"] button')).find(
      (b) => b.textContent?.trim() === "Delete",
    );
    await act(async () => click(confirm ?? null));

    expect(apiMocks.deleteSession).toHaveBeenCalledWith("sid-worker", "worker");
  });
});

// Master-detail: the list picks which session owns the main pane, so selecting
// a row must swap the transcript (and only then read it).
describe("SessionsPage master-detail transcript", () => {
  const firstRow = sessionRow("sid-first", "default", { title: "First" });
  const secondRow = sessionRow("sid-second", "default", { title: "Second" });

  it("opens on the first session and swaps the pane when another row is picked", async () => {
    apiMocks.getSessionMessages.mockImplementation(async (id: string) => ({
      messages: [{ role: "system", content: `body of ${id}`, timestamp: 1 }],
    }));
    await renderSessionsPage([firstRow, secondRow]);

    // No explicit pick yet — the first row stands in, so the pane is never blank.
    await waitFor(() =>
      apiMocks.getSessionMessages.mock.calls.some(([id]) => id === "sid-first"),
    );
    expect(document.body.textContent).toContain("body of sid-first");

    await selectRow(1);
    await waitFor(() =>
      apiMocks.getSessionMessages.mock.calls.some(([id]) => id === "sid-second"),
    );
    await waitFor(() => document.body.textContent?.includes("body of sid-second") === true);
    // …and the previous transcript is gone, not stacked next to it.
    expect(apiMocks.getSessionMessages).toHaveBeenLastCalledWith("sid-second", "default");
  });
});

// Auto-refresh is a monitor: it re-reads the transcript while the agent
// writes it in another process, and MUST NOT write to the session store.
describe("SessionsPage transcript live tail", () => {
  const liveRow = sessionRow("sid-live", "default", {
    title: "Monitored",
    is_active: true,
    message_count: 1,
  });
  const otherRow = sessionRow("sid-other", "default", { title: "Other" });
  const firstMessage = { role: "system", content: "first line", timestamp: 1 };
  const secondMessage = { role: "system", content: "second line", timestamp: 2 };
  const liveToggle = () => document.getElementById("sessions-live-tail-sid-live");

  it("re-reads the transcript on a timer, shows new messages, and writes nothing", async () => {
    // Fake-but-auto-advancing timers keep waitFor's real-time polling alive
    // while advanceTimersByTime drives the 3s cadence deterministically.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      apiMocks.getSessionMessages.mockResolvedValueOnce({
        messages: [firstMessage],
      });
      apiMocks.getSessionMessages.mockResolvedValue({
        messages: [firstMessage, secondMessage],
      });
      await renderSessionsPage([liveRow]);

      await waitFor(() => apiMocks.getSessionMessages.mock.calls.length >= 1);

      // Off until asked for.
      expect(liveToggle()?.getAttribute("aria-checked")).toBe("false");
      const beforeToggle = apiMocks.getSessionMessages.mock.calls.length;

      await act(async () => click(liveToggle()));
      expect(liveToggle()?.getAttribute("aria-checked")).toBe("true");

      await act(async () => {
        vi.advanceTimersByTime(3000);
      });
      await waitFor(() => apiMocks.getSessionMessages.mock.calls.length > beforeToggle);
      // The poll follows the pane's own profile, exactly like the initial read.
      expect(apiMocks.getSessionMessages).toHaveBeenLastCalledWith("sid-live", "default");
      await waitFor(() => document.body.textContent?.includes("second line") === true);

      // Read-only: polling must not reach for any mutating endpoint.
      expect(apiMocks.renameSession).not.toHaveBeenCalled();
      expect(apiMocks.deleteSession).not.toHaveBeenCalled();
      expect(apiMocks.bulkDeleteSessions).not.toHaveBeenCalled();
      expect(apiMocks.deleteEmptySessions).not.toHaveBeenCalled();
      expect(apiMocks.pruneSessions).not.toHaveBeenCalled();
      expect(apiMocks.importSessions).not.toHaveBeenCalled();

      // Switching off stops the cadence.
      await act(async () => click(liveToggle()));
      expect(liveToggle()?.getAttribute("aria-checked")).toBe("false");
      const afterDisable = apiMocks.getSessionMessages.mock.calls.length;
      await act(async () => {
        vi.advanceTimersByTime(15000);
      });
      expect(apiMocks.getSessionMessages.mock.calls.length).toBe(afterDisable);
    } finally {
      vi.useRealTimers();
    }
  });

  it("moves the cadence to the newly selected session and stops reading the old one", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await renderSessionsPage([liveRow, otherRow]);
      await waitFor(() => apiMocks.getSessionMessages.mock.calls.length >= 1);

      // The page-level switch is remembered across selections: a user watching
      // a run keeps watching when they look at another session.
      await act(async () => click(liveToggle()));
      await act(async () => {
        vi.advanceTimersByTime(3000);
      });
      await waitFor(() =>
        apiMocks.getSessionMessages.mock.calls.filter(([id]) => id === "sid-live").length >= 2,
      );

      await selectRow(1);
      await waitFor(() => Boolean(document.getElementById("sessions-live-tail-sid-other")));
      expect(
        document.getElementById("sessions-live-tail-sid-other")?.getAttribute("aria-checked"),
      ).toBe("true");

      const liveCallsAtSwitch = apiMocks.getSessionMessages.mock.calls.filter(
        ([id]) => id === "sid-live",
      ).length;
      await act(async () => {
        vi.advanceTimersByTime(9000);
      });
      await waitFor(() =>
        apiMocks.getSessionMessages.mock.calls.filter(([id]) => id === "sid-other").length >= 2,
      );
      // The pane is keyed by session id, so the old transcript's timer died
      // with it — no orphaned polls against a session nobody is reading.
      expect(
        apiMocks.getSessionMessages.mock.calls.filter(([id]) => id === "sid-live").length,
      ).toBe(liveCallsAtSwitch);
    } finally {
      vi.useRealTimers();
    }
  });
});

// Tool results (read_file, terminal dumps) are the long rows on a phone, so
// they render as a collapsed summary and mount the full body only on demand.
describe("SessionsPage collapsible tool results", () => {
  const toolRow = sessionRow("sid-tools", "default", {
    title: "Tool heavy",
    message_count: 1,
    tool_call_count: 1,
    preview: "read_file",
  });
  const toolMessage = {
    role: "tool",
    tool_name: "read_file",
    content: "first line of the file\nsecond line\nthird line",
    timestamp: 5,
  };

  // The whole bubble header is the toggle, so find it through the visible
  // tool label rather than a positional selector.
  const toolToggle = () => {
    const label = Array.from(document.querySelectorAll("button span")).find(
      (el) => el.textContent === "Tool: read_file",
    );
    return (label?.closest("button") ?? null) as HTMLButtonElement | null;
  };

  async function expandRow() {
    await renderSessionsPage([toolRow]);
    await selectRow();
  }

  it("collapses by default and mounts the full body only once expanded", async () => {
    apiMocks.getSessionMessages.mockResolvedValue({ messages: [toolMessage] });
    await expandRow();
    await waitFor(() => toolToggle() !== null);

    const collapsed = toolToggle()!;
    expect(collapsed.getAttribute("aria-expanded")).toBe("false");
    // The summary shows the tool name, a one-line preview and the line count…
    expect(collapsed.textContent).toContain("Tool: read_file");
    expect(collapsed.textContent).toContain("first line of the file");
    expect(collapsed.textContent).toContain("3 lines");
    // …and the body is not in the DOM at all while collapsed.
    const bodyId = collapsed.getAttribute("aria-controls")!;
    expect(document.getElementById(bodyId)).toBeNull();

    await act(async () => click(collapsed));
    const expanded = toolToggle()!;
    expect(expanded.getAttribute("aria-expanded")).toBe("true");
    expect(document.getElementById(expanded.getAttribute("aria-controls")!)).not.toBeNull();
    // The preview is replaced by the body, not shown alongside it.
    expect(expanded.textContent).not.toContain("first line of the file");

    await act(async () => click(toolToggle()));
    expect(toolToggle()!.getAttribute("aria-expanded")).toBe("false");
    expect(document.getElementById(bodyId)).toBeNull();
  });

  it("auto-expands a tool result that matches the active search", async () => {
    apiMocks.getSessionMessages.mockResolvedValue({
      messages: [
        { ...toolMessage, content: "needle in the haystack\nmore output" },
      ],
    });
    apiMocks.searchSessions.mockResolvedValue({ results: [toolRow] });
    await renderSessionsPage([toolRow]);

    const search = document.querySelector<HTMLInputElement>("input[placeholder]");
    if (!search) throw new Error("search input not rendered");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(
        search,
        "needle",
      );
      search.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await waitFor(() => apiMocks.searchSessions.mock.calls.length > 0);

    await selectRow();
    await waitFor(() => toolToggle() !== null);

    // The search hit is the row the reader asked for, so it starts open.
    expect(toolToggle()!.getAttribute("aria-expanded")).toBe("true");
  });
});

// A transcript is routinely hundreds of rows of tool output. The pane is
// viewport-locked (header pinned, session rail pinned on desktop), so the only
// way back to either end — or out to another session on a phone — is the
// floating bar in the corner.
describe("SessionsPage floating transcript controls", () => {
  const longRow = sessionRow("sid-long", "default", {
    title: "Long",
    message_count: 2,
  });
  const viewport = () =>
    document.querySelector<HTMLElement>(
      '[data-testid="session-transcript-viewport"]',
    );

  /** jsdom has no layout engine, so a scroll viewport has no extent to jump
   *  within: state the extent the real browser would report. */
  function stubScrollable(el: HTMLElement) {
    Object.defineProperty(el, "scrollHeight", {
      configurable: true,
      value: 4000,
    });
    Object.defineProperty(el, "clientHeight", {
      configurable: true,
      value: 800,
    });
  }

  it("jumps the transcript viewport back to the top and down to the newest turn", async () => {
    apiMocks.getSessionMessages.mockResolvedValue({
      messages: [
        { role: "system", content: "oldest turn", timestamp: 1 },
        { role: "system", content: "newest turn", timestamp: 2 },
      ],
    });
    await renderSessionsPage([longRow]);
    await selectRow();
    await waitFor(() => document.body.textContent?.includes("newest turn") === true);

    const el = viewport();
    if (!el) throw new Error("transcript viewport not rendered");
    stubScrollable(el);
    // A reader parked somewhere in the middle of a long run.
    el.scrollTop = 1200;

    await act(async () => click(button("Back to top")));
    expect(el.scrollTop).toBe(0);

    await act(async () => click(button("Jump to latest")));
    expect(el.scrollTop).toBe(el.scrollHeight);
  });

  it("opens the session-list drawer from the floating bar on a phone", async () => {
    stubNarrowViewport();
    apiMocks.getSessionMessages.mockResolvedValue({
      messages: [{ role: "system", content: "body", timestamp: 1 }],
    });
    await renderSessionsPage([longRow], { rowActionsVisible: false });
    await waitFor(() => viewport() !== null);

    expect(document.getElementById("sessions-list-panel")).toBeNull();
    await act(async () => click(button("Switch session")));
    await waitFor(() => Boolean(document.getElementById("sessions-list-panel")));
    expect(button("Switch session")!.getAttribute("aria-expanded")).toBe("true");
  });
});

// Below lg the list is not a permanent rail: it lives behind a drawer button
// in the transcript header, and picking a session closes it.
describe("SessionsPage mobile session drawer", () => {
  const firstRow = sessionRow("sid-first", "default", { title: "First" });
  const secondRow = sessionRow("sid-second", "default", { title: "Second" });

  it("opens the list from the transcript header, switches session, and closes", async () => {
    stubNarrowViewport();
    apiMocks.getSessionMessages.mockImplementation(async (id: string) => ({
      messages: [{ role: "system", content: `body of ${id}`, timestamp: 1 }],
    }));
    await renderSessionsPage([firstRow, secondRow], { rowActionsVisible: false });

    // The desktop rail is not rendered at all in this mode.
    expect(document.getElementById("sessions-list-panel")).toBeNull();

    await act(async () => click(button("Session list")));
    await waitFor(() => Boolean(document.getElementById("sessions-list-panel")));
    expect(button("Session list")!.getAttribute("aria-expanded")).toBe("true");

    // Picking a row swaps the pane and dismisses the drawer in one gesture.
    await selectRow(1);
    await waitFor(() =>
      apiMocks.getSessionMessages.mock.calls.some(([id]) => id === "sid-second"),
    );
    await waitFor(() => document.getElementById("sessions-list-panel") === null);
    await waitFor(() => document.body.textContent?.includes("body of sid-second") === true);
  });
});

// On a phone the transcript pane IS the page: the app frame and the page
// header stand down, and the list-level controls move into the session drawer
// the pane's own button opens. Nothing is dropped, it is one tap away — and
// the takeover has to be handed back when the page stops owning the viewport,
// or every other page would lose its header.
describe("SessionsPage phone immersive transcript", () => {
  const row = sessionRow("sid-immersive", "default", { title: "Immersive" });
  const chatsSegment = () =>
    Array.from(document.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Chats",
    ) ?? null;

  function shell() {
    const setImmersive = vi.fn();
    return {
      setImmersive,
      value: {
        immersive: false,
        setImmersive,
        openNavigation: vi.fn(),
      },
    };
  }

  beforeEach(() => {
    apiMocks.getSessionMessages.mockResolvedValue({
      messages: [{ role: "system", content: "body", timestamp: 1 }],
    });
  });

  it("asks the app frame for the viewport and keeps the list controls in the drawer", async () => {
    stubNarrowViewport();
    const { setImmersive, value } = shell();
    await renderSessionsPage([row], { rowActionsVisible: false, shell: value });
    await waitFor(() => Boolean(button("Session list")));

    // The pane took the viewport...
    await waitFor(() => setImmersive.mock.calls.some(([on]) => on === true));
    // ...which means the toolbar is not spending a row above the transcript,
    // here replaced by the pane's own header carrying the navigation opener.
    expect(chatsSegment()).toBeNull();
    expect(button("Open navigation")).not.toBeNull();

    // It is not lost: the session drawer holds it.
    await act(async () => click(button("Session list")));
    await waitFor(() => Boolean(chatsSegment()));
    expect(document.body.textContent).toContain("Import sessions");

    const prune = Array.from(document.querySelectorAll("#sessions-list-panel button")).find(
      (entry) => entry.textContent?.trim() === "Prune old sessions",
    );
    await act(async () => click(prune ?? null));
    expect(document.getElementById("sessions-list-panel")).toBeNull();
    expect(document.querySelector('[role="dialog"] input#prune-days')).not.toBeNull();
  });

  it("keeps the toolbar on the page while there is no session to own it", async () => {
    stubNarrowViewport();
    const { setImmersive, value } = shell();
    // An empty list renders the placeholder instead of the pane — and with it
    // no session-list button, so the toolbar must stay reachable on the page.
    await renderSessionsPage([], {
      ready: () => Boolean(chatsSegment()),
      shell: value,
    });
    expect(setImmersive.mock.calls).toContainEqual([false]);
    expect(setImmersive.mock.calls).not.toContainEqual([true]);
    expect(button("Open navigation")).toBeNull();
    expect(document.querySelector('input[placeholder="Search message content..."]')).not.toBeNull();
  });

  it("gives the app frame back when the page unmounts", async () => {
    stubNarrowViewport();
    const { setImmersive, value } = shell();
    await renderSessionsPage([row], { rowActionsVisible: false, shell: value });
    await waitFor(() => setImmersive.mock.calls.some(([on]) => on === true));

    await act(async () => root.unmount());
    expect(setImmersive).toHaveBeenLastCalledWith(false);
  });

  it("leaves the desktop pane free of the phone top bar", async () => {
    const { value } = shell();
    await renderSessionsPage([row], { shell: value });
    await waitFor(() => Boolean(button("Delete session")));
    expect(button("Open navigation")).toBeNull();
    expect(button("Session list")).toBeNull();
  });
});

// A phone in History has one job: read the transcript. The store-wide stats
// strip is reference data, so below lg it must not spend a row of the height
// the transcript pane needs — while desktop and the Overview tab keep it.
describe("SessionsPage narrow-screen transcript height", () => {
  const row = sessionRow("sid-height", "default", { title: "Height" });
  const transcriptViewport = () =>
    document.querySelector('[data-testid="session-transcript-viewport"]');

  beforeEach(() => {
    apiMocks.getSessionMessages.mockResolvedValue({
      messages: [{ role: "system", content: "body", timestamp: 1 }],
    });
  });

  it("keeps the store-stats strip on desktop", async () => {
    await renderSessionsPage([row]);
    expect(document.body.textContent).toContain("Active in store");
  });

  it("drops the store-stats strip on a phone so the transcript owns the viewport", async () => {
    stubNarrowViewport();
    await renderSessionsPage([row], { rowActionsVisible: false });
    await waitFor(() => transcriptViewport() !== null);
    expect(document.body.textContent).not.toContain("Active in store");
  });
});

describe("SessionsPage subagent category", () => {
  it("queries the subagents explicitly in both the list and message search", async () => {
    await renderSessionsPage([sessionRow("sid-cli", "default")]);
    const subagents = Array.from(container.querySelectorAll("button")).find(
      (entry) => entry.textContent?.trim() === "Subagents",
    );
    const delegate = sessionRow("sid-delegate", "worker", { source: "subagent", title: "Delegate run" });
    apiMocks.getSessions.mockImplementation(async (limit, offset, options) => ({
      sessions: limit === 20 && options.source === "subagent" ? [delegate] : [],
      total: 1, limit, offset,
    }));
    apiMocks.searchSessions.mockResolvedValue({
      results: [{ ...delegate, session_id: delegate.id, snippet: "delegate output" }],
    });
    await act(async () => click(subagents ?? null));
    const options = { source: "subagent", includeSubagents: true };
    expect(apiMocks.getSessions).toHaveBeenCalledWith(20, 0, options);
    expect(apiMocks.getSessionMessages).toHaveBeenCalledWith(delegate.id, "worker");

    const search = container.querySelector<HTMLInputElement>('input[placeholder="Search message content..."]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(search, "delegate");
      search.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await waitFor(() => container.textContent?.includes("delegate output") === true);
    expect(apiMocks.searchSessions).toHaveBeenCalledWith("delegate", options);
  });
});

describe("SessionsPage bulk delete", () => {
  it("keeps the active session in the rail and transcript while refreshing the list", async () => {
    const active = sessionRow("sid-active", "worker", { title: "Active session", is_active: true });
    const ended = sessionRow("sid-ended", "worker", { title: "Ended session" });
    apiMocks.bulkDeleteSessions.mockResolvedValue({ deleted: 1, skipped_active: [active.id] });
    await renderSessionsPage([active, ended]);
    apiMocks.getSessions.mockImplementation(() => new Promise(() => {}));
    await act(async () => {
      for (const checkbox of document.querySelectorAll('button[aria-label="Select session"]')) click(checkbox);
    });
    await act(async () => click(button("Delete 2")));
    const confirm = Array.from(document.querySelectorAll('[role="alertdialog"] button')).find(
      (entry) => entry.textContent?.trim() === "Delete",
    );
    await act(async () => click(confirm ?? null));

    expect(apiMocks.bulkDeleteSessions).toHaveBeenCalledWith([active.id, ended.id], "worker");
    expect(rowHeaders()).toHaveLength(1);
    expect(rowHeaders()[0].textContent).toContain("Active session");
    expect(document.querySelector('[aria-label="Transcript"]')?.textContent).toContain("Active session");
    expect(document.body.textContent).toContain("1 deleted; 1 kept because a turn is running");
  });
});

describe("structured reasoning rendering (#59957)", () => {
  it("renders assistant reasoning from a multimodal body as prose and labeled code blocks", async () => {
    apiMocks.getSessionMessages.mockResolvedValue({
      session_id: "sid-reasoning",
      messages: [
        { role: "user", content: "run the tool" },
        {
          role: "assistant",
          content: [
            { type: "text", text: '<thinking>I will run the tool now. <action>tool_call</action><result>{"ok":true}</result></thinking> Done.' },
            { type: "image_url", image_url: { url: "data:image/png;base64,AAAA" } },
          ],
        },
      ],
    });
    await renderSessionsPage([sessionRow("sid-reasoning", "default", { title: "Reasoning" })]);
    await waitFor(() => (document.body.textContent ?? "").includes("tool_call"));

    const text = document.body.textContent ?? "";
    // No raw wrapper tags cluttering the transcript — the core bug.
    expect(text).not.toContain("<thinking>");
    expect(text).not.toContain("</thinking>");
    expect(text).not.toContain("<action>");
    expect(text).not.toContain("</action>");
    expect(text).not.toContain("<result>");
    expect(text).not.toContain("</result>");
    expect(text).toContain("I will run the tool now.");
    expect(text).toContain('{"ok":true}');
    expect(text).toContain("Action");
    expect(text).toContain("Result");
    expect(text).toContain("[image]");
    expect(text).not.toContain("base64");
    // Action and result payloads land in code blocks.
    expect(document.querySelectorAll("pre code").length).toBeGreaterThanOrEqual(2);
  });

  it("keeps literal known tags in user messages on the Markdown path", async () => {
    apiMocks.getSessionMessages.mockResolvedValue({
      session_id: "sid-reasoning",
      messages: [
        {
          role: "user",
          content: 'Please echo <action>tool_call</action> and <result>{"ok":true}</result> literally.',
        },
      ],
    });
    await renderSessionsPage([sessionRow("sid-reasoning", "default", { title: "Echo" })]);
    await waitFor(() => (document.body.textContent ?? "").includes("Please echo"));

    const text = document.body.textContent ?? "";
    expect(text).toContain("<action>tool_call</action>");
    expect(text).toContain('<result>{"ok":true}</result>');
    expect(document.querySelectorAll("pre code").length).toBe(0);
  });
});

describe("SessionsPage header slots across navigation", () => {
  it("leaves the next page's header action in place", async () => {
    apiMocks.getSessions.mockResolvedValue({ sessions: [], total: 0, limit: 20, offset: 0 });
    function NextPage() {
      const { setEnd } = usePageHeader();
      useLayoutEffect(() => {
        setEnd(<button>Next action</button>);
        return () => setEnd(null);
      }, [setEnd]);
      return null;
    }
    function GoNext() {
      const navigate = useNavigate();
      return <button onClick={() => navigate("/next")}>Go next</button>;
    }
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
    await act(async () =>
      root.render(
        <I18nProvider>
          <MemoryRouter initialEntries={["/sessions"]}>
            <SystemActionsProvider>
              <ProfileProvider>
                <GoNext />
                <PageHeaderProvider pluginTabs={[]}>
                  <Routes>
                    <Route path="/sessions" element={<SessionsPage />} />
                    <Route path="/next" element={<NextPage />} />
                  </Routes>
                </PageHeaderProvider>
              </ProfileProvider>
            </SystemActionsProvider>
          </MemoryRouter>
        </I18nProvider>,
      ),
    );
    const header = () => container.querySelector("header")?.textContent ?? "";
    await waitFor(() => header().includes("Prune old sessions"));

    const goNext = Array.from(container.querySelectorAll("button")).find((b) => b.textContent === "Go next");
    await act(async () => click(goNext ?? null));

    expect(header()).toContain("Next action");
    expect(header()).not.toContain("Prune old sessions");
  });
});
