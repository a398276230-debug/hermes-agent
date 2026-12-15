import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useState,
  useCallback,
  useRef,
  type ReactNode,
} from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Database,
  ListFilter,
  MessageSquare,
  Trash2,
  Clock,
  X,
  Eraser,
  Upload,
  Archive,
} from "lucide-react";
import { api, authedFetch } from "@/lib/api";
import { formatSessionPruneResult } from "@/lib/session-prune";
import { sessionCategoryQuery } from "@/lib/session-filters";
import { shouldRefreshSessions } from "@/lib/session-refresh";
import {
  sourceBelongsToCategory,
  sourceLabel,
  sourceVisual,
  type SessionFilterCategory,
  type SourceSelectionsByCategory,
} from "@/lib/session-source";
import { importSummary, parseImportSessions } from "@/lib/session-import";
import type {
  SessionInfo,
  SessionSearchResult,
  SessionStoreStats,
  StatusResponse,
} from "@/lib/api";
import { cn, timeAgo } from "@/lib/utils";
import { PlatformsCard } from "@/components/PlatformsCard";
import { SessionListPanel } from "@/components/SessionListPanel";
import { SessionTranscriptPane } from "@/components/SessionTranscriptPane";
import { BottomSheet } from "@nous-research/ui/ui/components/bottom-sheet";
import { Toast } from "@nous-research/ui/ui/components/toast";
import { Button } from "@nous-research/ui/ui/components/button";
import { Checkbox } from "@nous-research/ui/ui/components/checkbox";
import { Segmented } from "@nous-research/ui/ui/components/segmented";
import { Spinner } from "@nous-research/ui/ui/components/spinner";
import { Badge } from "@nous-research/ui/ui/components/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@nous-research/ui/ui/components/card";
import { DeleteConfirmDialog } from "@/components/DeleteConfirmDialog";
import { useConfirmDelete } from "@nous-research/ui/hooks/use-confirm-delete";
import { Input } from "@nous-research/ui/ui/components/input";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@nous-research/ui/ui/components/dialog";
import { useSystemActions } from "@/contexts/useSystemActions";
import { useToast } from "@nous-research/ui/hooks/use-toast";
import { useI18n } from "@/i18n";
import { usePageHeader } from "@/contexts/usePageHeader";
import { useAppShell } from "@/contexts/useAppShell";
import { PluginSlot } from "@/plugins";
import { isDashboardEmbeddedChatEnabled } from "@/lib/dashboard-flags";
import { apiErrorFromResponse, errorMessage } from "@/lib/api-error";

type SessionsView = "list" | "overview";

const PAGE_SIZE = 20;

/** Dashboard breakpoint the sidebar/drawer split switches on (matches ChatPage). */
const NARROW_MEDIA_QUERY = "(max-width: 1023px)";

function SessionsPagination({
  className,
  compact = false,
  onPageChange,
  page,
  total,
}: SessionsPaginationProps) {
  const { t } = useI18n();
  const pageCount = Math.ceil(total / PAGE_SIZE);

  return (
    <div
      className={`flex items-center ${compact ? "gap-1" : "justify-between pt-2"}${className ? ` ${className}` : ""}`}
    >
      {!compact && (
        <span className="text-xs text-muted-foreground">
          {page * PAGE_SIZE + 1}–{Math.min((page + 1) * PAGE_SIZE, total)}{" "}
          {t.common.of} {total}
        </span>
      )}

      <div className="flex items-center gap-1">
        <Button
          outlined
          size="icon"
          disabled={page === 0}
          onClick={() => onPageChange(page - 1)}
          aria-label={t.sessions.previousPage}
        >
          <ChevronLeft />
        </Button>
        <span className="px-2 text-xs text-muted-foreground">
          {t.common.page} {page + 1} {t.common.of} {pageCount}
        </span>
        <Button
          outlined
          size="icon"
          disabled={(page + 1) * PAGE_SIZE >= total}
          onClick={() => onPageChange(page + 1)}
          aria-label={t.sessions.nextPage}
        >
          <ChevronRight />
        </Button>
      </div>
    </div>
  );
}

export default function SessionsPage() {
  const [sessions, setSessions] = useState<SessionInfo[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(0);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState("");
  // The session whose transcript fills the main pane. ``null`` means "no
  // explicit pick yet" — the derived ``selectedSession`` below falls back to
  // the first visible row so the pane is never empty while rows exist.
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(
    null,
  );
  // One switch for the whole pane: a user monitoring a conversation wants the
  // live tail to stay on as they move between sessions. Default off —
  // polling is opt-in.
  const [liveTail, setLiveTail] = useState(false);
  // Mobile only: the session list lives in a bottom-sheet drawer below lg.
  const [narrow, setNarrow] = useState(
    () =>
      typeof window !== "undefined" &&
      window.matchMedia(NARROW_MEDIA_QUERY).matches,
  );
  const [listDrawerOpen, setListDrawerOpen] = useState(false);
  const [searchResults, setSearchResults] = useState<
    SessionSearchResult[] | null
  >(null);
  const [searching, setSearching] = useState(false);
  const importInputRef = useRef<HTMLInputElement | null>(null);
  const logScrollRef = useRef<HTMLPreElement | null>(null);
  const [status, setStatus] = useState<StatusResponse | null>(null);
  const [overviewSessions, setOverviewSessions] = useState<SessionInfo[]>([]);
  const [view, setView] = useState<SessionsView>("overview");
  const [sessionCategory, setSessionCategory] =
    useState<SessionFilterCategory>("chats");
  const [sourceSelectionsByCategory, setSourceSelectionsByCategory] =
    useState<SourceSelectionsByCategory>({
      chats: null,
      automation: null,
      subagents: null,
      all: null,
    });
  const [sourceMenuOpen, setSourceMenuOpen] = useState(false);
  const sourceMenuRef = useRef<HTMLDivElement | null>(null);
  const sessionsRequestRef = useRef(0);
  // Count of empty (no-message, ended, non-archived) sessions across the
  // entire DB, populated by /api/sessions/empty/count. Used to:
  //   • hide the "Delete empty" button when there's nothing to clean up
  //   • show "(N)" alongside the label
  //   • surface the count in the confirm dialog body
  // Refreshed on mount, after single-session deletes, and after the bulk
  // delete itself — none of those code paths can update the global empty
  // count from local state alone (per-page list != global DB count).
  const [emptyCount, setEmptyCount] = useState(0);
  const [deleteEmptyOpen, setDeleteEmptyOpen] = useState(false);
  const [deletingEmpty, setDeletingEmpty] = useState(false);
  // Bulk-select-then-delete state. ``selectedIds`` is a Set so per-row
  // checkbox toggles and ``has()`` lookups are O(1); we wrap mutations
  // in a fresh Set so React notices the change (mutating in place
  // wouldn't trigger a re-render).
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  // Index of the last row whose checkbox was clicked WITHOUT shift,
  // resolved against the currently visible (post-search) ``filtered``
  // list. Used as the anchor for shift-click range select — matches the
  // Gmail / Notion / file-explorer convention. ``null`` means "no
  // anchor yet", in which case shift-click degrades to a plain toggle.
  const lastClickedIndexRef = useRef<number | null>(null);
  const [deleteSelectedOpen, setDeleteSelectedOpen] = useState(false);
  const [deletingSelected, setDeletingSelected] = useState(false);
  const [stats, setStats] = useState<SessionStoreStats | null>(null);
  const [pruneOpen, setPruneOpen] = useState(false);
  const [pruneDays, setPruneDays] = useState("90");
  const [pruning, setPruning] = useState(false);
  const [importingSessions, setImportingSessions] = useState(false);
  const { toast, showToast } = useToast();
  const { t } = useI18n();
  const { setAfterTitle, setEnd } = usePageHeader();
  const { activeAction, actionStatus, dismissLog } = useSystemActions();
  const { setImmersive, openNavigation } = useAppShell();
  const resumeInChatEnabled = isDashboardEmbeddedChatEnabled();
  const selectedSources = sourceSelectionsByCategory[sessionCategory];

  const pinnedSourceSelections = useMemo(
    () =>
      Object.values(sourceSelectionsByCategory).flatMap(
        (selection) => selection ?? [],
      ),
    [sourceSelectionsByCategory],
  );

  const allSourceOptions = useMemo(() => {
    const entries = Object.entries(stats?.by_source ?? {}).sort(
      ([aSource, aCount], [bSource, bCount]) =>
        bCount - aCount || sourceLabel(aSource).localeCompare(sourceLabel(bSource)),
    );
    const seen = new Set(entries.map(([source]) => source));
    for (const source of pinnedSourceSelections) {
      if (!seen.has(source)) {
        entries.unshift([source, 0]);
        seen.add(source);
      }
    }
    return entries;
  }, [pinnedSourceSelections, stats]);

  const allSourceNames = useMemo(
    () => allSourceOptions.map(([source]) => source),
    [allSourceOptions],
  );

  const sessionQueryOptions = useMemo(
    () => sessionCategoryQuery(sessionCategory, selectedSources),
    [sessionCategory, selectedSources],
  );

  const categoryDefaultSources = useMemo(() => {
    return allSourceNames.filter((source) =>
      sourceBelongsToCategory(source, sessionCategory),
    );
  }, [sessionCategory, allSourceNames]);

  const sourceOptions = useMemo(() => {
    const selected = new Set(selectedSources ?? []);
    return allSourceOptions.filter(
      ([source]) =>
        sourceBelongsToCategory(source, sessionCategory) || selected.has(source),
    );
  }, [allSourceOptions, selectedSources, sessionCategory]);

  const effectiveSelectedSources = selectedSources ?? categoryDefaultSources;

  const selectedSourceSet = useMemo(
    () => new Set(effectiveSelectedSources),
    [effectiveSelectedSources],
  );

  const defaultSourceFilterLabel = useMemo(() => {
    if (sessionCategory === "subagents") return t.sessions.filterSubagents;
    if (sessionCategory === "chats") return "Any chat source";
    if (sessionCategory === "automation") return "Any automation source";
    return t.sessions.anySource;
  }, [sessionCategory, t.sessions.anySource, t.sessions.filterSubagents]);

  const sourceMenuTitle = useMemo(() => {
    if (sessionCategory === "subagents") return t.sessions.filterSubagents;
    if (sessionCategory === "chats") return "Chat sources";
    if (sessionCategory === "automation") return "Automation sources";
    return t.sessions.sourceFilter;
  }, [sessionCategory, t.sessions.sourceFilter, t.sessions.filterSubagents]);

  const sourceFilterLabel = useMemo(() => {
    if (selectedSources === null) {
      return defaultSourceFilterLabel;
    }
    if (selectedSources.length === 0) {
      return "No sources";
    }
    if (selectedSources.length === 1) {
      return sourceLabel(selectedSources[0], t.sessions.sourceSubagent);
    }
    return `${selectedSources.length} sources`;
  }, [defaultSourceFilterLabel, selectedSources, t.sessions.sourceSubagent]);

  const refreshEmptyCount = useCallback(() => {
    api
      .getEmptySessionsCount()
      .then((r) => setEmptyCount(r.count))
      .catch(() => {});
  }, []);

  const clearSelection = useCallback(() => {
    setSelectedIds(new Set());
    lastClickedIndexRef.current = null;
  }, []);

  useLayoutEffect(() => {
    if (loading) {
      setAfterTitle(null);
      return;
    }
    setAfterTitle(
      <Badge tone="secondary" className="text-xs tabular-nums">
        {total}
      </Badge>,
    );
    return () => {
      setAfterTitle(null);
    };
  }, [loading, setAfterTitle, total]);

  useLayoutEffect(() => {
    setEnd(
      <Button
        outlined
        size="sm"
        onClick={() => setPruneOpen(true)}
        prefix={<Archive />}
      >
        Prune old sessions
      </Button>,
    );
    return () => {
      setEnd(null);
    };
  }, [setEnd]);

  useEffect(() => {
    if (!sourceMenuOpen) return;

    const handlePointerDown = (event: PointerEvent) => {
      if (!sourceMenuRef.current?.contains(event.target as Node)) {
        setSourceMenuOpen(false);
      }
    };

    document.addEventListener("pointerdown", handlePointerDown);
    return () => {
      document.removeEventListener("pointerdown", handlePointerDown);
    };
  }, [sourceMenuOpen]);

  // Track the narrow breakpoint in JS as well as CSS: the session list is
  // rendered once, either as the desktop sidebar or inside the mobile drawer,
  // so only one search box / row set exists in the DOM at a time.
  useEffect(() => {
    const mql = window.matchMedia(NARROW_MEDIA_QUERY);
    const sync = () => setNarrow(mql.matches);
    sync();
    mql.addEventListener("change", sync);
    return () => mql.removeEventListener("change", sync);
  }, []);

  useEffect(() => {
    const mql = window.matchMedia("(min-width: 1024px)");
    const onChange = (event: MediaQueryListEvent) => {
      if (event.matches) setListDrawerOpen(false);
    };
    mql.addEventListener("change", onChange);
    return () => mql.removeEventListener("change", onChange);
  }, []);

  useEffect(() => {
    if (!listDrawerOpen) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setListDrawerOpen(false);
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [listDrawerOpen]);

  const loadSessions = useCallback((p: number, silent = false) => {
    // ``silent`` skips the loading spinner so background refreshes
    // (triggered when the overview poll detects a new session from
    // another process) don't flicker the whole page or drop the user's
    // scroll position.
    const requestId = silent
      ? sessionsRequestRef.current
      : sessionsRequestRef.current + 1;
    if (!silent) sessionsRequestRef.current = requestId;
    if (!silent) setLoading(true);
    api
      .getSessions(PAGE_SIZE, p * PAGE_SIZE, sessionQueryOptions)
      .then((resp) => {
        if (requestId !== sessionsRequestRef.current) return;
        setSessions(resp.sessions);
        setTotal(resp.total);
      })
      .catch(() => {})
      .finally(() => {
        if (requestId !== sessionsRequestRef.current) return;
        if (!silent) setLoading(false);
      });
  }, [sessionQueryOptions]);

  const loadStats = useCallback(() => {
    api
      .getSessionStats()
      .then(setStats)
      .catch(() => {});
  }, []);

  const handleImportSessions = useCallback(
    async (files: FileList | null) => {
      const file = files?.[0];
      if (!file) return;
      setImportingSessions(true);
      try {
        const text = await file.text();
        const importedSessions = parseImportSessions(text);
        const result = await api.importSessions(importedSessions);
        showToast(`Import complete: ${importSummary(result)}`, "success");
        clearSelection();
        loadSessions(page, true);
        loadStats();
        refreshEmptyCount();
      } catch (error) {
        showToast(`Import failed: ${errorMessage(error)}`, "error");
      } finally {
        setImportingSessions(false);
        if (importInputRef.current) importInputRef.current.value = "";
      }
    },
    [
      clearSelection,
      loadSessions,
      loadStats,
      page,
      refreshEmptyCount,
      showToast,
    ],
  );

  useEffect(() => {
    loadStats();
  }, [loadStats]);

  // Refs for the overview poll's new-session detection. The poll effect
  // below is mounted once with stable deps, so it reads the current page
  // and the last-seen newest session id through refs instead of capturing
  // stale values. ``newestSeenRef`` starts null so the first poll sets a
  // baseline without triggering a redundant reload (mount already loads).
  const newestSeenRef = useRef<string | null>(null);
  const pageRef = useRef(page);

  useEffect(() => {
    pageRef.current = page;
  }, [page]);

  // A live-tail poll that brought in new messages also aged the row's own
  // counters (message_count / tool_call_count / is_active), which only the
  // list response carries. Reload the visible page silently — same shape as
  // the overview poll's refresh, so no spinner and no scroll jump.
  const refreshListSilently = useCallback(() => {
    loadSessions(pageRef.current, true);
  }, [loadSessions]);

  useEffect(() => {
    let cancelled = false;
    queueMicrotask(() => {
      if (cancelled) return;
      loadSessions(page);
      refreshEmptyCount();
    });
    return () => {
      cancelled = true;
    };
  }, [loadSessions, page, refreshEmptyCount]);

  useEffect(() => {
    let cancelled = false;
    const loadOverview = () => {
      api
        .getStatus()
        .then((nextStatus) => {
          if (!cancelled) setStatus(nextStatus);
        })
        .catch(() => {});
      api
        .getSessions(50, 0, sessionQueryOptions)
        .then((r) => {
          if (cancelled) return;
          setOverviewSessions(r.sessions);
          // The dashboard server and a terminal CLI are separate
          // processes sharing one session DB — there is no push channel,
          // so we detect sessions created in another process here. The
          // overview poll already fetches the 50 newest sessions, so we
          // reuse its head id as a cheap change signal: when it changes,
          // silently refresh the paginated list so the new session shows
          // up in real time without a visible loading flicker.
          const newest = r.sessions[0]?.id ?? null;
          if (shouldRefreshSessions(newestSeenRef.current, newest)) {
            loadSessions(pageRef.current, true);
          }
          newestSeenRef.current = newest;
        })
        .catch(() => {});
    };
    loadOverview();
    const id = setInterval(loadOverview, 5000);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
  }, [loadSessions, sessionQueryOptions]);

  useEffect(() => {
    const el = logScrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [actionStatus?.lines]);

  // Wrapped setters that ALSO clear the bulk selection. The user's
  // mental model is "I'm selecting what I can see" — carrying a
  // selection across a page change, search input, or view switch
  // would arm invisible rows for deletion, which is the exact footgun
  // the confirm dialog can't catch. Doing this at the call sites
  // instead of in a ``useEffect`` keeps us out of the
  // react-hooks/set-state-in-effect lint trap and the cascading
  // re-render it warns about.
  const goToPage = useCallback(
    (p: number) => {
      setPage(p);
      clearSelection();
    },
    [clearSelection],
  );
  const updateSearch = useCallback(
    (value: string) => {
      setSearch(value);
      if (value.trim()) setView("list");
      clearSelection();
    },
    [clearSelection],
  );
  const switchView = useCallback(
    (next: SessionsView) => {
      setView(next);
      clearSelection();
    },
    [clearSelection],
  );

  const updateSessionCategory = useCallback(
    (value: string) => {
      setSessionCategory(value as SessionFilterCategory);
      setSourceMenuOpen(false);
      setPage(0);
      setSelectedSessionId(null);
      clearSelection();
    },
    [clearSelection],
  );

  const toggleSourceFilter = useCallback(
    (source: string) => {
      setSourceSelectionsByCategory((currentByCategory) => {
        const current = currentByCategory[sessionCategory];
        const next = new Set(current ?? categoryDefaultSources);
        if (next.has(source)) {
          next.delete(source);
        } else {
          next.add(source);
        }
        const nextSelection = sourceOptions
          .map(([optionSource]) => optionSource)
          .filter((optionSource) => next.has(optionSource));
        return {
          ...currentByCategory,
          [sessionCategory]: nextSelection,
        };
      });
      setPage(0);
      setSelectedSessionId(null);
      clearSelection();
    },
    [categoryDefaultSources, clearSelection, sessionCategory, sourceOptions],
  );

  const clearSourceFilters = useCallback(() => {
    setSourceSelectionsByCategory((currentByCategory) => ({
      ...currentByCategory,
      [sessionCategory]: null,
    }));
    setPage(0);
    setSelectedSessionId(null);
    clearSelection();
  }, [clearSelection, sessionCategory]);

  // A slow search from the previous category or query must not replace the
  // current rows (and their owning profiles).
  useEffect(() => {
    const query = search.trim();
    let cancelled = false;
    const timer = setTimeout(() => {
      setSearchResults(null);
      setSearching(Boolean(query));
      if (!query) return;
      api.searchSessions(query, sessionQueryOptions)
        .then((resp) => {
          if (!cancelled) setSearchResults(resp.results);
        })
        .catch(() => {})
        .finally(() => {
          if (!cancelled) setSearching(false);
        });
    }, query ? 300 : 0);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [search, sessionQueryOptions]);

  // The profile a listed row was read from — the store that owns it. Every
  // per-row request (delete, rename, export, messages) must go there, not to
  // the global management profile, which lags the row (it stays "" while the
  // sticky active profile equals the dashboard process's own, so the request
  // hits the process store — a delete then "succeeds" as already_absent).
  // Current search rows carry the same stamp; an unstamped row from an older
  // backend still falls back to the management profile.
  const rowProfile = useCallback(
    (id: string) => (searchResults ?? sessions).find((s) => s.id === id)?.profile,
    [searchResults, sessions],
  );

  const sessionDelete = useConfirmDelete({
    onDelete: useCallback(
      async (id: string) => {
        try {
          await api.deleteSession(id, rowProfile(id));
          setSessions((prev) => prev.filter((s) => s.id !== id));
          setSearchResults((prev) => prev?.filter((s) => s.id !== id) ?? null);
          setTotal((prev) => Math.max(0, prev - 1));
          if (selectedSessionId === id) setSelectedSessionId(null);
          // Drop the deleted ID from any active bulk-select set — it
          // can't bulk-delete a row that's already gone.
          setSelectedIds((prev) => {
            if (!prev.has(id)) return prev;
            const next = new Set(prev);
            next.delete(id);
            return next;
          });
          // A single-session delete might have been an empty one — re-fetch
          // the global empty count so the button hides itself / its badge
          // ticks down without waiting for the next page navigation.
          refreshEmptyCount();
          showToast(t.sessions.sessionDeleted, "success");
          loadStats();
        } catch {
          showToast(t.sessions.failedToDelete, "error");
          throw new Error("delete failed");
        }
      },
      [
        selectedSessionId,
        refreshEmptyCount,
        rowProfile,
        showToast,
        loadStats,
        t.sessions.sessionDeleted,
        t.sessions.failedToDelete,
      ],
    ),
  });

  /** Toggle one row's selection. When ``event.shiftKey`` is true AND we
   *  have a previous anchor, every row between the anchor and the
   *  current index (inclusive) is set to the current row's NEW state —
   *  matches Gmail/Notion/file-explorer semantics. ``visibleList`` must
   *  be the currently rendered list (post-search), since indices are
   *  resolved against what the user is actually looking at.
   */
  const handleSelectClick = useCallback(
    (event: React.MouseEvent, index: number, visibleList: SessionInfo[]) => {
      const id = visibleList[index]?.id;
      if (!id) return;
      setSelectedIds((prev) => {
        const next = new Set(prev);
        const wasSelected = next.has(id);
        const willSelect = !wasSelected;

        const anchor = lastClickedIndexRef.current;
        // Shift-click extends the selection from the anchor to here.
        // Skip if there's no anchor or the anchor is outside the
        // visible list — in those cases fall through to a plain toggle
        // (the click also resets the anchor below).
        if (event.shiftKey && anchor !== null && anchor < visibleList.length) {
          const [lo, hi] =
            anchor <= index ? [anchor, index] : [index, anchor];
          for (let i = lo; i <= hi; i++) {
            const rowId = visibleList[i]?.id;
            if (!rowId) continue;
            if (willSelect) next.add(rowId);
            else next.delete(rowId);
          }
        } else if (willSelect) {
          next.add(id);
        } else {
          next.delete(id);
        }
        return next;
      });
      // Always update the anchor to the most recent click — even when
      // it was a shift-click that extended a range, the user's next
      // shift-click should anchor from here, not from two steps back.
      lastClickedIndexRef.current = index;
    },
    [],
  );

  const selectAllOnPage = useCallback((visibleList: SessionInfo[]) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      for (const s of visibleList) next.add(s.id);
      return next;
    });
  }, []);

  const handleDeleteSelected = useCallback(async () => {
    const ids = Array.from(selectedIds);
    if (ids.length === 0) {
      setDeleteSelectedOpen(false);
      return;
    }
    setDeletingSelected(true);
    try {
      // The selection comes from one listed page, so its rows share one
      // owning profile; a mixed selection falls back to the management profile.
      const owners = new Set(ids.map(rowProfile));
      const resp = await api.bulkDeleteSessions(
        ids,
        owners.size === 1 ? [...owners][0] : undefined,
      );
      const skipped = new Set(resp.skipped_active ?? []);
      showToast(
        skipped.size
          ? t.sessions.selectedSessionsSkippedActive
              .replace("{deleted}", String(resp.deleted))
              .replace("{count}", String(skipped.size))
          : t.sessions.selectedSessionsDeleted.replace("{count}", String(resp.deleted)),
        skipped.size ? "error" : "success",
      );
      setDeleteSelectedOpen(false);
      // Leave rows that still own a live turn in both the list and search results.
      const deletedSet = new Set(ids.filter((id) => !skipped.has(id)));
      setSessions((prev) => prev.filter((s) => !deletedSet.has(s.id)));
      setSearchResults((prev) => prev?.filter((s) => !deletedSet.has(s.id)) ?? null);
      setTotal((prev) => Math.max(0, prev - resp.deleted));
      if (selectedSessionId && deletedSet.has(selectedSessionId)) {
        setSelectedSessionId(null);
      }
      clearSelection();
      loadSessions(page, true);
      refreshEmptyCount();
    } catch {
      showToast(t.sessions.failedToDeleteSelected, "error");
    } finally {
      setDeletingSelected(false);
    }
  }, [
    clearSelection,
    selectedSessionId,
    loadSessions,
    page,
    refreshEmptyCount,
    rowProfile,
    selectedIds,
    showToast,
    t.sessions.failedToDeleteSelected,
    t.sessions.selectedSessionsDeleted,
    t.sessions.selectedSessionsSkippedActive,
  ]);

  const handleDeleteEmpty = useCallback(async () => {
    setDeletingEmpty(true);
    try {
      const resp = await api.deleteEmptySessions();
      // Show count in the toast so users get confirmation of the actual
      // number removed (which may differ slightly from `emptyCount` if a
      // session entered/left the "empty" set between the count fetch and
      // the delete — e.g. an active session just ended without sending
      // any messages).
      showToast(
        t.sessions.emptySessionsDeleted.replace(
          "{count}",
          String(resp.deleted),
        ),
        "success",
      );
      setDeleteEmptyOpen(false);
      // Reload the current page so any newly-vanished empty sessions
      // drop out of the visible list, and re-fetch the empty count so
      // the button hides itself.
      loadSessions(page);
      refreshEmptyCount();
    } catch {
      showToast(t.sessions.failedToDeleteEmpty, "error");
    } finally {
      setDeletingEmpty(false);
    }
  }, [
    loadSessions,
    page,
    refreshEmptyCount,
    showToast,
    t.sessions.emptySessionsDeleted,
    t.sessions.failedToDeleteEmpty,
  ]);

  const handleRename = useCallback(
    async (id: string, title: string, profile?: string) => {
      try {
        await api.renameSession(id, title, profile ?? rowProfile(id));
        setSessions((prev) =>
          prev.map((s) => (s.id === id ? { ...s, title } : s)),
        );
        setSearchResults((prev) =>
          prev?.map((s) => (s.id === id ? { ...s, title } : s)) ?? null,
        );
        setOverviewSessions((prev) =>
          prev.map((s) => (s.id === id ? { ...s, title } : s)),
        );
        showToast("Session renamed", "success");
        loadStats();
      } catch {
        showToast("Failed to rename session", "error");
      }
    },
    [rowProfile, showToast, loadStats],
  );

  const handleExport = useCallback(
    async (id: string) => {
      try {
        const res = await authedFetch(api.exportSessionUrl(id, rowProfile(id)));
        if (!res.ok) {
          throw apiErrorFromResponse(res.status, await res.text().catch(() => ""), res.url);
        }
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `session-${id}.json`;
        a.click();
        URL.revokeObjectURL(url);
      } catch {
        showToast("Failed to export session", "error");
      }
    },
    [rowProfile, showToast],
  );

  const handlePrune = useCallback(async () => {
    const days = parseInt(pruneDays, 10);
    if (!Number.isFinite(days) || days < 0) {
      showToast("Enter a valid number of days", "error");
      return;
    }
    setPruning(true);
    try {
      const resp = await api.pruneSessions(days);
      showToast(formatSessionPruneResult(resp), "success");
      setPruneOpen(false);
      loadSessions(0);
      setPage(0);
      loadStats();
    } catch {
      showToast("Failed to prune sessions", "error");
    } finally {
      setPruning(false);
    }
  }, [pruneDays, showToast, loadSessions, loadStats]);

  const pendingSession = sessionDelete.pendingId
    ? (searchResults ?? sessions).find((s) => s.id === sessionDelete.pendingId)
    : null;

  // Build snippet map from search results (session_id → snippet)
  const snippetMap = new Map<string, string>();
  if (searchResults) {
    for (const r of searchResults) {
      snippetMap.set(r.session_id, r.snippet);
      snippetMap.set(r.id, r.snippet);
    }
  }

  const filtered = searchResults ?? sessions;

  const platformEntries = status
    ? Object.entries(status.gateway_platforms ?? {})
    : [];
  const recentSessions = overviewSessions
    .filter((s) => !s.is_active)
    .slice(0, 5);

  const isSearching = Boolean(search.trim());
  const showOverviewTab =
    platformEntries.length > 0 || recentSessions.length > 0;
  const showList = view === "list" || isSearching || !showOverviewTab;
  const showPagination = showList && !isSearching && total > PAGE_SIZE;

  // The session whose transcript is on screen. An explicit pick wins while it
  // is still in the visible list; otherwise the first visible row stands in,
  // so the main pane is never blank while sessions exist. Derived rather than
  // synced through an effect: no extra render, and no stale selection to clean
  // up when the list is reloaded, filtered or paged.
  const selectedSession = useMemo(() => {
    if (!showList || filtered.length === 0) return null;
    return filtered.find((s) => s.id === selectedSessionId) ?? filtered[0];
  }, [filtered, selectedSessionId, showList]);

  /**
   * Whether the transcript pane owns the whole phone viewport.
   *
   * Below lg the master-detail row is one column, so the page header, the
   * profile banner row and the list toolbar were stacking three bars above a
   * transcript that had barely half the screen left. While a session is on
   * screen the pane becomes the page: `App.tsx` drops the app header, the
   * `PageHeaderProvider` bar stands down, the toolbar moves into the session
   * drawer (opened from the pane's own button) and the pane header carries the
   * navigation hamburger instead. Desktop keeps the full frame — the flag only
   * ever hides chrome inside a `max-lg:` variant.
   *
   * Requires a selected session on purpose: with an empty list the pane (and
   * with it the only way back to the toolbar) does not render at all.
   */
  const transcriptOwnsViewport = narrow && showList && selectedSession !== null;

  useEffect(() => {
    setImmersive(transcriptOwnsViewport);
    return () => setImmersive(false);
  }, [setImmersive, transcriptOwnsViewport]);

  const emptyListMessage = search
    ? t.sessions.noMatch
    : selectedSources !== null || sessionCategory !== "chats"
      ? t.sessions.noSessionsInFilter
      : t.sessions.noSessions;
  const emptyListHint =
    !search && sessionCategory === "chats" && selectedSources === null
      ? t.sessions.startConversation
      : undefined;

  const alerts: { message: string; detail?: string }[] = [];
  if (status) {
    if (status.gateway_state === "startup_failed") {
      alerts.push({
        message: t.status.gatewayFailedToStart,
        detail: status.gateway_exit_reason ?? undefined,
      });
    }
    const failedPlatformEntries = platformEntries.filter(
      ([, info]) => info.state === "fatal" || info.state === "disconnected",
    );
    for (const [name, info] of failedPlatformEntries) {
      const stateLabel =
        info.state === "fatal"
          ? t.status.platformError
          : t.status.platformDisconnected;
      alerts.push({
        message: `${name.charAt(0).toUpperCase() + name.slice(1)} ${stateLabel}`,
        detail: info.error_message ?? undefined,
      });
    }
  }

  const selectionBar =
    selectedIds.size > 0 ? (
      <div
        className="flex flex-wrap items-center gap-2 border-b border-primary/30 bg-primary/[0.06] px-2 py-2"
        role="region"
        aria-label={t.sessions.selectedCount.replace(
          "{count}",
          String(selectedIds.size),
        )}
      >
        <span className="font-mondwest normal-case text-xs text-primary tabular-nums">
          {t.sessions.selectedCount.replace("{count}", String(selectedIds.size))}
        </span>
        {filtered.some((s) => !selectedIds.has(s.id)) && (
          <Button
            ghost
            size="xs"
            onClick={() => selectAllOnPage(filtered)}
            aria-label={t.sessions.selectAllOnPage}
            title={t.sessions.selectAllOnPage}
          >
            <span className="font-mondwest normal-case text-xs">
              {t.sessions.selectAllOnPage}
            </span>
          </Button>
        )}
        <Button
          ghost
          size="xs"
          onClick={clearSelection}
          aria-label={t.sessions.clearSelection}
          title={t.sessions.clearSelection}
        >
          <span className="font-mondwest normal-case text-xs">
            {t.sessions.clearSelection}
          </span>
        </Button>
        <Button
          outlined
          destructive
          size="xs"
          className="ml-auto"
          onClick={() => {
            setListDrawerOpen(false);
            setDeleteSelectedOpen(true);
          }}
          aria-label={t.sessions.deleteSelected.replace(
            "{count}",
            String(selectedIds.size),
          )}
          title={t.sessions.deleteSelected.replace(
            "{count}",
            String(selectedIds.size),
          )}
          prefix={<Trash2 />}
        >
          <span className="font-mondwest normal-case text-xs">
            {t.sessions.deleteSelected.replace(
              "{count}",
              String(selectedIds.size),
            )}
          </span>
        </Button>
      </div>
    ) : null;

  const listPanel = (className: string, footer?: ReactNode) => (
    <SessionListPanel
      activeId={selectedSession?.id ?? null}
      className={className}
      emptyMessage={emptyListMessage}
      emptyHint={emptyListHint}
      footer={footer}
      onDelete={(id) => {
        setListDrawerOpen(false);
        sessionDelete.requestDelete(id);
      }}
      onExport={handleExport}
      onRename={handleRename}
      onRowCheckClick={handleSelectClick}
      onSearchChange={updateSearch}
      onSelect={(id) => {
        setSelectedSessionId(id);
        setListDrawerOpen(false);
      }}
      resumeInChatEnabled={resumeInChatEnabled}
      search={search}
      searching={searching}
      selectionBar={selectionBar}
      selectedIds={selectedIds}
      sessions={filtered}
      snippetMap={snippetMap}
    />
  );

  const drawerPagination =
    showPagination ? (
      <SessionsPagination
        compact
        page={page}
        total={total}
        onPageChange={goToPage}
      />
    ) : undefined;

  // The list-level controls: category segments, source filter, view switch,
  // bulk delete, import. Below lg they move into the session drawer — the
  // transcript owns the viewport, so the chrome that used to stack above it
  // lives in the sheet the pane's session-list button opens instead.
  const listToolbar =
    (showOverviewTab && !isSearching) || showList ? (
      <div className="flex w-full min-w-0 flex-wrap items-center gap-1.5 sm:gap-3">
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2 sm:gap-3">
          <Segmented
            className="w-fit shrink-0"
            size={narrow ? "sm" : "md"}
            value={sessionCategory}
            onChange={updateSessionCategory}
            options={[
              { value: "chats", label: t.sessions.filterChats },
              { value: "subagents", label: t.sessions.filterSubagents },
              { value: "automation", label: t.sessions.filterAutomation },
              { value: "all", label: t.sessions.filterAll },
            ]}
          />

          <div ref={sourceMenuRef} className="relative shrink-0">
            <Button
              outlined
              size="sm"
              prefix={<ListFilter />}
              suffix={
                <ChevronDown
                  className={`transition-transform ${sourceMenuOpen ? "rotate-180" : ""}`}
                />
              }
              className="h-7 min-w-[10rem] max-w-[14rem] justify-between text-xs lg:h-8"
              aria-label={t.sessions.sourceFilter}
              aria-expanded={sourceMenuOpen}
              onClick={() => setSourceMenuOpen((open) => !open)}
            >
              <span className="min-w-0 truncate">{sourceFilterLabel}</span>
            </Button>

            {sourceMenuOpen && (
              <div
                className="absolute left-0 top-full z-30 mt-1 w-[18rem] max-w-[calc(100vw-2rem)] border border-border bg-background-base shadow-lg"
              >
                <div className="flex items-center justify-between gap-2 border-b border-border px-2 py-1.5">
                  <span className="min-w-0 truncate text-xs text-muted-foreground">
                    {sourceMenuTitle}
                  </span>
                  {selectedSources !== null && (
                    <Button
                      ghost
                      size="xs"
                      onClick={clearSourceFilters}
                      className="shrink-0"
                    >
                      {t.common.clear}
                    </Button>
                  )}
                </div>
                <div className="max-h-64 overflow-y-auto p-1">
                  {sourceOptions.length === 0 ? (
                    <div className="px-2 py-2 text-xs text-muted-foreground">
                      {sourceMenuTitle}
                    </div>
                  ) : (
                    sourceOptions.map(([source, count]) => {
                      const selected = selectedSourceSet.has(source);
                      const visual = sourceVisual(source);
                      const SourceIcon = visual.icon;

                      return (
                        <div
                          key={source}
                          className="flex min-w-0 items-center gap-2 px-2 py-1.5 hover:bg-secondary/40"
                        >
                          <Checkbox
                            checked={selected}
                            onClick={(event) => {
                              event.stopPropagation();
                              toggleSourceFilter(source);
                            }}
                            aria-label={`${t.sessions.sourceFilter}: ${sourceLabel(source, t.sessions.sourceSubagent)}`}
                          />
                          <button
                            type="button"
                            className="flex min-w-0 flex-1 items-center gap-2 text-left text-xs"
                            onClick={() => toggleSourceFilter(source)}
                          >
                            <SourceIcon className={`h-3.5 w-3.5 shrink-0 ${visual.color}`} />
                            <span className="min-w-0 flex-1 truncate">
                              {sourceLabel(source, t.sessions.sourceSubagent)}
                            </span>
                            <span className="shrink-0 tabular-nums text-muted-foreground">
                              {count}
                            </span>
                          </button>
                        </div>
                      );
                    })
                  )}
                </div>
              </div>
            )}
          </div>

          {showOverviewTab && !isSearching && (
            <Segmented
              className="w-fit shrink-0"
              size={narrow ? "sm" : "md"}
              value={view}
              onChange={switchView}
              options={[
                { value: "overview", label: t.sessions.overview },
                { value: "list", label: t.sessions.history },
              ]}
            />
          )}

          {showList && emptyCount > 0 && !isSearching && (
            <Button
              outlined
              destructive
              size="sm"
              className="shrink-0"
              onClick={() => {
                setListDrawerOpen(false);
                setDeleteEmptyOpen(true);
              }}
              aria-label={t.sessions.deleteEmpty}
              title={t.sessions.deleteEmpty}
              prefix={<Eraser />}
            >
              <span className="font-mondwest normal-case text-xs">
                {t.sessions.deleteEmpty} ({emptyCount})
              </span>
            </Button>
          )}

          {transcriptOwnsViewport && (
            <Button
              outlined
              size="sm"
              onClick={() => {
                setListDrawerOpen(false);
                setPruneOpen(true);
              }}
              prefix={<Archive />}
            >
              Prune old sessions
            </Button>
          )}

          {!isSearching && (
            <Button
              outlined
              size="sm"
              className="shrink-0"
              disabled={importingSessions}
              onClick={() => importInputRef.current?.click()}
              aria-label="Import exported sessions"
              title="Import exported session JSON or JSONL"
              prefix={importingSessions ? <Spinner /> : <Upload />}
            >
              <span className="font-mondwest normal-case text-xs">
                Import sessions
              </span>
            </Button>
          )}
        </div>

        {showPagination && !narrow && (
          <SessionsPagination
            compact
            className="shrink-0 sm:ml-auto"
            page={page}
            total={total}
            onPageChange={goToPage}
          />
        )}
      </div>
    ) : null;

  if (loading) {
    return (
      <div className="flex items-center justify-center py-24">
        <Spinner className="text-2xl text-primary" />
      </div>
    );
  }

  return (
    /* The page is viewport-locked (`App.tsx` gives this route an `flex-1
       min-h-0` outlet, like chat/docs) so the master-detail row owns a
       definite height: the transcript scrolls inside its own viewport and the
       session rail next to it never scrolls out of reach. The page-level
       `overflow-y-auto` is the escape hatch for a short viewport where the
       chrome above the row (stats, alerts, toolbar) would leave the row less
       than `min-h` — then the page scrolls instead of clipping. */
    <div className="flex min-h-0 min-w-0 w-full max-w-full flex-1 flex-col gap-3 overflow-x-hidden overflow-y-auto lg:gap-4">
      <PluginSlot name="sessions:top" />
      <Toast toast={toast} />
      <input
        ref={importInputRef}
        type="file"
        accept=".json,.jsonl,application/json,application/x-ndjson"
        className="hidden"
        onChange={(event) => void handleImportSessions(event.currentTarget.files)}
      />

      <DeleteConfirmDialog
        open={sessionDelete.isOpen}
        onCancel={sessionDelete.cancel}
        onConfirm={sessionDelete.confirm}
        title={t.sessions.confirmDeleteTitle}
        description={
          pendingSession?.title && pendingSession.title !== "Untitled"
            ? `"${pendingSession.title}" — ${t.sessions.confirmDeleteMessage}`
            : t.sessions.confirmDeleteMessage
        }
        loading={sessionDelete.isDeleting}
      />

      <DeleteConfirmDialog
        open={deleteEmptyOpen}
        onCancel={() => setDeleteEmptyOpen(false)}
        onConfirm={handleDeleteEmpty}
        title={t.sessions.deleteEmptyConfirmTitle}
        description={t.sessions.deleteEmptyConfirmMessage.replace(
          "{count}",
          String(emptyCount),
        )}
        loading={deletingEmpty}
      />

      <DeleteConfirmDialog
        open={deleteSelectedOpen}
        onCancel={() => setDeleteSelectedOpen(false)}
        onConfirm={handleDeleteSelected}
        title={t.sessions.deleteSelectedConfirmTitle.replace(
          "{count}",
          String(selectedIds.size),
        )}
        description={t.sessions.deleteSelectedConfirmMessage.replace(
          "{count}",
          String(selectedIds.size),
        )}
        loading={deletingSelected}
      />

      <Dialog
        open={pruneOpen}
        onOpenChange={(open) => {
          if (!pruning) setPruneOpen(open);
        }}
      >
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle>Prune old sessions</DialogTitle>
            <DialogDescription>
              Permanently remove archived sessions whose last activity is older
              than the given number of days. Active sessions are never pruned.
            </DialogDescription>
          </DialogHeader>
          <div className="flex flex-col gap-1.5">
            <label
              htmlFor="prune-days"
              className="text-xs font-medium text-muted-foreground"
            >
              Older than (days)
            </label>
            <Input
              id="prune-days"
              type="number"
              min={0}
              value={pruneDays}
              onChange={(e) => setPruneDays(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") void handlePrune();
              }}
              disabled={pruning}
            />
          </div>
          <DialogFooter>
            <Button
              outlined
              onClick={() => setPruneOpen(false)}
              disabled={pruning}
            >
              {t.common.cancel}
            </Button>
            <Button
              destructive
              onClick={() => void handlePrune()}
              disabled={pruning}
              className="gap-1.5"
            >
              {pruning && <Spinner className="text-sm" />}
              Prune
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Store-wide counters are reference data, not the task at hand. On a
          phone in History the transcript pane is the whole point of the page,
          so the strip stands down and the card keeps its height; it stays on
          desktop everywhere and on a phone in Overview, where the store
          summary is the subject. */}
      {stats && !(narrow && showList) && (
        <div className="flex flex-wrap items-center gap-x-6 gap-y-2 border border-border bg-background-base/40 px-4 py-3">
          <div className="flex flex-col">
            <span className="text-lg font-semibold tabular-nums leading-none">
              {stats.total}
            </span>
            <span className="text-xs text-muted-foreground">Total</span>
          </div>
          <div className="flex flex-col">
            <span className="text-lg font-semibold tabular-nums leading-none text-success">
              {stats.active_store}
            </span>
            <span className="text-xs text-muted-foreground">Active in store</span>
          </div>
          <div className="flex flex-col">
            <span className="text-lg font-semibold tabular-nums leading-none">
              {stats.archived}
            </span>
            <span className="text-xs text-muted-foreground">Archived</span>
          </div>
          <div className="flex flex-col">
            <span className="text-lg font-semibold tabular-nums leading-none">
              {stats.messages}
            </span>
            <span className="text-xs text-muted-foreground">Messages</span>
          </div>
          {Object.keys(stats.by_source).length > 0 && (
            <div className="flex flex-col">
              <span className="text-lg font-semibold tabular-nums leading-none">
                {Object.keys(stats.by_source).length}
              </span>
              <span className="text-xs text-muted-foreground">Sources</span>
            </div>
          )}
        </div>
      )}

      {alerts.length > 0 && (
        <div className="border border-destructive/30 bg-destructive/[0.06] p-4">
          <div className="flex items-start gap-3">
            <AlertTriangle className="h-5 w-5 text-destructive shrink-0 mt-0.5" />
            <div className="flex flex-col gap-2 min-w-0">
              {alerts.map((alert, i) => (
                <div key={i}>
                  <p className="text-sm font-medium text-destructive">
                    {alert.message}
                  </p>
                  {alert.detail && (
                    <p className="text-xs text-destructive/70 mt-0.5">
                      {alert.detail}
                    </p>
                  )}
                </div>
              ))}
            </div>
          </div>
        </div>
      )}

      {activeAction && (
        <div className="border border-border bg-background-base/50">
          <div className="flex items-center justify-between gap-2 border-b border-border px-3 py-2">
            <div className="flex items-center gap-2 min-w-0">
              {actionStatus?.running ? (
                <Spinner className="shrink-0 text-[0.875rem] text-warning" />
              ) : actionStatus?.exit_code === 0 ? (
                <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-success" />
              ) : actionStatus !== null ? (
                <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-destructive" />
              ) : (
                <Spinner className="shrink-0 text-[0.875rem] text-muted-foreground" />
              )}

              <span className="text-xs font-mondwest tracking-[0.12em] truncate">
                {activeAction === "restart"
                  ? t.status.restartGateway
                  : t.status.updateHermes}
              </span>

              <Badge
                tone={
                  actionStatus?.running
                    ? "warning"
                    : actionStatus?.exit_code === 0
                      ? "success"
                      : actionStatus
                        ? "destructive"
                        : "outline"
                }
                className="text-xs shrink-0"
              >
                {actionStatus?.running
                  ? t.status.running
                  : actionStatus?.exit_code === 0
                    ? t.status.actionFinished
                    : actionStatus
                      ? `${t.status.actionFailed} (${actionStatus.exit_code ?? "?"})`
                      : t.common.loading}
              </Badge>
            </div>

            <Button
              ghost
              size="icon"
              onClick={dismissLog}
              className="shrink-0 text-text-secondary hover:text-foreground"
              aria-label={t.common.close}
            >
              <X />
            </Button>
          </div>

          <pre
            ref={logScrollRef}
            className="max-h-72 overflow-auto px-3 py-2 font-mono-ui text-xs leading-relaxed whitespace-pre-wrap break-all"
          >
            {actionStatus?.lines && actionStatus.lines.length > 0
              ? actionStatus.lines.join("\n")
              : t.status.waitingForOutput}
          </pre>
        </div>
      )}

      {transcriptOwnsViewport ? null : listToolbar}

      {showList ? (
        <>
          {/* Master-detail. Below lg the main pane owns the screen and the list
              moves into the drawer; from lg up both panes sit side by side with
              the list as a fixed right-hand rail. Either way the row is a
              bounded viewport (`flex-1 min-h-0`): each pane scrolls inside
              itself, and the transcript header + quick-jump bar stay put.
              `min-h-[18rem]` keeps the pane usable when the chrome above is
              tall; the page scrolls rather than collapsing it. While
              `transcriptOwnsViewport` no chrome sits above the row at all, but
              the floor stays for the case where a tall error/action banner is
              the only thing on screen. */}
          <div
            className={cn(
              "flex w-full min-w-0 flex-1 flex-col gap-3 lg:min-h-0 lg:flex-row lg:gap-4",
              transcriptOwnsViewport ? "min-h-0" : "min-h-[18rem]",
            )}
          >
            {selectedSession ? (
              <SessionTranscriptPane
                key={JSON.stringify([selectedSession.profile, selectedSession.id])}
                session={selectedSession}
                liveTailEnabled={liveTail}
                onToggleLiveTail={setLiveTail}
                onLiveChange={refreshListSilently}
                highlight={search || undefined}
                onOpenList={
                  narrow ? () => setListDrawerOpen(true) : undefined
                }
                listOpen={listDrawerOpen}
                onOpenNav={transcriptOwnsViewport ? openNavigation : undefined}
              />
            ) : narrow && !listDrawerOpen ? (
              listPanel("flex-1", drawerPagination)
            ) : (
              <div className="flex min-h-0 min-w-0 flex-1 flex-col items-center justify-center border border-border bg-background-base/40 p-8 text-center text-muted-foreground">
                <MessageSquare className="mb-3 h-8 w-8 opacity-40" />
                <p className="text-sm font-medium">
                  {t.sessions.selectSessionPrompt}
                </p>
              </div>
            )}

            {!narrow &&
              listPanel(
                "hidden lg:flex lg:w-72 lg:shrink-0 xl:w-80 2xl:w-96",
              )}
          </div>

          {/* The sheet layers above standard dialogs; unmount it when a
              list action opens a confirmation. */}
          {narrow && !(sessionDelete.isOpen || deleteEmptyOpen || deleteSelectedOpen || pruneOpen) && (
            <BottomSheet
              open={listDrawerOpen}
              onClose={() => setListDrawerOpen(false)}
              title={t.sessions.sessionList}
              backdropDismissLabel={t.common.close}
            >
              <div id="sessions-list-panel" className="px-3 pt-3">
                {/* The list-level chrome the pane took over: it lives here on
                    a phone, so nothing is lost — it is one deliberate tap
                    away instead of a permanent row of screen. */}
                {transcriptOwnsViewport ? listToolbar : null}
                {listPanel(
                  "h-[65dvh] flex-none border-0 bg-transparent",
                  drawerPagination,
                )}
              </div>
            </BottomSheet>
          )}
        </>
      ) : (
        <div className="flex min-w-0 flex-col gap-4 pb-[calc(2rem+env(safe-area-inset-bottom,0px))] lg:pb-0">
          {platformEntries.length > 0 && status && (
            <PlatformsCard platforms={platformEntries} />
          )}

          {recentSessions.length > 0 && (
            <Card className="min-w-0 max-w-full overflow-hidden">
              <CardHeader className="min-w-0">
                <div className="flex min-w-0 items-center gap-2">
                  <Clock className="h-5 w-5 shrink-0 text-muted-foreground" />
                  <CardTitle className="min-w-0 truncate text-base">
                    {t.status.recentSessions}
                  </CardTitle>
                </div>
              </CardHeader>

              <CardContent className="grid min-w-0 gap-3">
                {recentSessions.map((s) => (
                  <div
                    key={s.id}
                    className="flex min-w-0 max-w-full flex-col gap-2 border border-border p-3 sm:flex-row sm:items-center sm:justify-between"
                  >
                    <div className="flex min-w-0 flex-1 flex-col gap-1">
                      <span
                        className={`font-mondwest normal-case min-w-0 truncate text-sm ${s.title ? "font-medium" : "text-muted-foreground italic"}`}
                      >
                        {s.title ??
                          (s.preview
                            ? s.preview.slice(0, 60)
                            : t.common.untitled)}
                      </span>

                      <span className="min-w-0 break-words text-xs text-muted-foreground">
                        {s.model && (
                          <>
                            <span className="font-mono-ui">
                              {s.model.split("/").pop()}
                            </span>{" "}
                            ·{" "}
                          </>
                        )}
                        {s.message_count} {t.common.msgs} ·{" "}
                        {timeAgo(s.last_active)}
                      </span>

                      {s.preview && s.title && (
                        <p className="font-mondwest normal-case min-w-0 max-w-full text-xs leading-snug text-text-tertiary [overflow-wrap:anywhere]">
                          {s.preview}
                        </p>
                      )}
                    </div>

                    <Badge
                      tone="outline"
                      className="shrink-0 self-start text-xs sm:self-center"
                    >
                      <Database className="mr-1 h-3 w-3" />
                      {s.source ? sourceLabel(s.source, t.sessions.sourceSubagent) : "local"}
                    </Badge>
                  </div>
                ))}
              </CardContent>
            </Card>
          )}
        </div>
      )}

      <PluginSlot name="sessions:bottom" />
    </div>
  );
}

interface SessionsPaginationProps {
  className?: string;
  compact?: boolean;
  onPageChange: (page: number) => void;
  page: number;
  total: number;
}
