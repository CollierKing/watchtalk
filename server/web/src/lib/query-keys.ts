import { FILTER_NAMES, type Filters } from "./api.ts";

// MARK: - Query-key registry

/** Every TanStack Query key of the app. A key holds each input that changes what its query fetches. */

const filterKey = (filters: Filters) => FILTER_NAMES.map((name) => `${name}=${filters[name] ?? ""}`).join("|");

export const queryKeys = {
  server: { all: ["server"] as const },
  weeks: {
    all: ["weeks"] as const,
    list: (filters: Filters) => ["weeks", filterKey(filters)] as const,
  },
  calls: {
    all: ["calls"] as const,
    list: (filters: Filters, limit: number) => ["calls", "list", filterKey(filters), limit] as const,
    detail: (id: string) => ["calls", "detail", id] as const,
  },
  benchmark: { all: ["benchmark"] as const },
  settings: { all: ["settings"] as const },
  eluvixStatus: { all: ["eluvix-status"] as const },
  recordings: { all: ["recordings"] as const },
  checkIns: { all: ["check-ins"] as const },
  chat: {
    state: ["chat", "state"] as const,
    /** One run of a thread's messages per place it was opened at: the newest (null) or a message. */
    messagesAll: (thread: number) => ["chat", "messages", thread] as const,
    messages: (thread: number, anchor: number | null) => ["chat", "messages", thread, anchor ?? "newest"] as const,
    threadsAll: ["chat", "threads"] as const,
    threads: (search: string) => ["chat", "threads", search] as const,
    search: (search: string) => ["chat", "search", search] as const,
    callThread: (sessionId: string) => ["chat", "call", sessionId] as const,
  },
} as const;
