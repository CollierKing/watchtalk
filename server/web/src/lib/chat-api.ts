import { ApiError } from "./api.ts";

// MARK: - Types (the Python server's JSON: chat_api.py, chat_store.py, chat.py)

export interface ChatStep {
  seq: number;
  kind: "model" | "tool";
  name: string;
  /** A tool call's arguments as the model wrote them. */
  args: unknown;
  /** A tool's result as the tool gave it, or its error. */
  result: string | null;
  /** Null while it runs: ok, invalid_args, input_error, unavailable, error, timeout, stopped. */
  outcome: string | null;
  ms: number | null;
  /** A model call's numbers: ttft_ms, call_ms, input_tokens, output_tokens, eval_ms, load_ms, ... */
  stats: Record<string, number> | null;
}

export interface ChatTurnStats {
  ms: number;
  model_calls: number;
  tool_calls: number;
  first_text_ms?: number;
  ttft_ms?: number;
  input_tokens?: number;
  output_tokens?: number;
  eval_ms?: number;
  prompt_eval_ms?: number;
  load_ms?: number;
  model_ms: number;
  tool_ms: number;
  tokens_per_s?: number;
}

export interface ChatTurn {
  id: number;
  started: string;
  ended: string | null;
  ms: number | null;
  /** answered, no_answer, stopped, interrupted (a restart), error:<type>. */
  outcome: string | null;
  stats: Partial<ChatTurnStats>;
  /** The MLflow trace, when tracing is on. */
  trace: string | null;
  steps: ChatStep[];
}

/** Where a message was said: typed in the web app, spoken on a call, or left as a voicemail. */
export type MessageSource = "typed" | "spoken" | "voicemail";

/** Something that happened in a thread, between its words: a call started or ended, a ring was missed. */
export type ThreadEvent = "call_started" | "call_ended" | "missed_call";

export interface ChatMessage {
  id: number;
  at: string;
  role: "user" | "assistant" | "event";
  /** An event's kind (`ThreadEvent`), else the words. */
  text: string;
  thread_id: number;
  /** Null on events. */
  source: MessageSource | null;
  /** An event's details: session_id, origin, caller, duration_s, ended_by, voicemail_id, from. */
  meta: Record<string, string | number | null> | null;
  /** A reply's turn; null on the user's messages, events and a voicemail. */
  turn: ChatTurn | null;
}

export interface ChatPage {
  messages: ChatMessage[];
  has_older: boolean;
  has_newer: boolean;
}

/** ringing: "Call me" is ringing the Watch; live: the thread's call is going on. */
export type CallState = "ringing" | "live";

export interface ChatState {
  available: boolean;
  running: { turn_id: number; thread_id: number } | null;
  /** The thread with the latest message, which the page opens at. */
  newest: number | null;
  /** By thread id. */
  calls: Record<string, CallState>;
  /** Whether "Call me" can ring: push is set up and a Watch registered. */
  can_call: boolean;
  time_zone: string | null;
}

export interface ChatHit {
  id: number;
  at: string;
  role: "user" | "assistant";
  thread_id: number;
  source: MessageSource | null;
  /** The match is between \u0002 and \u0003. */
  snippet: string;
}

/** How a thread started: written in the web app, you called, WatchTalk rang, or a missed ring's voicemail. */
export type ThreadOrigin = "chat" | "watch" | "ring" | "voicemail";

/** live: recent, or a call or reply going on; pending: waiting for its summary; failed: none could be made. */
export type ThreadState = "done" | "live" | "pending" | "failed";

export interface ChatThread {
  id: number;
  origin: ThreadOrigin;
  /** A ring's title on the Watch ("Lunch check-in"). */
  caller: string | null;
  started: string;
  updated: string;
  count: number;
  title: string | null;
  summary: string | null;
  /** The start of its first message. */
  opening: string | null;
  state: ThreadState;
  call: CallState | null;
}

export interface ChatThreads {
  months: { month: string; weeks: { week: string; threads: ChatThread[] }[] }[];
  /** With a search, the threads whose title or summary match. */
  matching: number[] | null;
  time_zone: string | null;
}

/** Where a run of messages starts: the newest, before or after a message, or centred on one. */
export type PageCursor = { before?: number; after?: number; around?: number };

export type TurnEvent =
  | { event: "user"; data: { message: ChatMessage } }
  | { event: "step"; data: ChatStep }
  | { event: "text"; data: { text: string } }
  | { event: "done"; data: { message: ChatMessage } };

// MARK: - Client

const BASE = "/api/dashboard/chat";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await send(path, init);
  return (await response.json()) as T;
}

async function send(path: string, init?: RequestInit): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(`${BASE}${path}`, {
      ...init,
      headers: { Accept: "application/json", ...(init?.body ? { "Content-Type": "application/json" } : {}) },
    });
  } catch {
    throw new ApiError(0, "The WatchTalk server is not answering.");
  }
  if (!response.ok) {
    const body = (await response.json().catch(() => null)) as { error?: string } | null;
    throw new ApiError(response.status, body?.error ?? `The server answered with HTTP ${response.status}.`);
  }
  return response;
}

const cursorQuery = (cursor: PageCursor, limit: number) => {
  const params = new URLSearchParams({ limit: String(limit) });
  for (const [key, value] of Object.entries(cursor)) if (value !== undefined) params.set(key, String(value));
  return `?${params.toString()}`;
};

export const chatApi = {
  /** The page opened: the server has the model ready for a first message. */
  open: () => request<ChatState>(""),
  status: () => request<ChatState>("/status"),
  threads: (q: string) => request<ChatThreads>(`/threads${q ? `?${new URLSearchParams({ q }).toString()}` : ""}`),
  thread: (id: number) => request<ChatThread>(`/threads/${id}`),
  page: (thread: number, cursor: PageCursor, limit: number) =>
    request<ChatPage>(`/threads/${thread}/messages${cursorQuery(cursor, limit)}`),
  search: (q: string) => request<{ hits: ChatHit[] }>(`/search?${new URLSearchParams({ q }).toString()}`),
  /** "Call me": rings the Watch, and the call goes on with this thread. */
  call: (thread: number) => request<{ result: string }>(`/threads/${thread}/call`, { method: "POST" }),
  /** The thread a call wrote to, or null. */
  callThread: async (sessionId: string) => {
    try {
      return (await request<{ thread_id: number }>(`/calls/${encodeURIComponent(sessionId)}`)).thread_id;
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) return null;
      throw error;
    }
  },
  stop: () => request<{ stopped: boolean }>("/stop", { method: "POST" }),
  /** Sends a message, in `thread` or a new thread; the answer is the turn's events. */
  sendMessage: (text: string, thread: number | null, signal: AbortSignal) =>
    send("/messages", { method: "POST", body: JSON.stringify(thread === null ? { text } : { text, thread_id: thread }), signal }),
  /** The running turn's events from its start, or null when none runs. */
  live: async (signal: AbortSignal) => {
    const response = await send("/live", { signal });
    return response.status === 204 ? null : response;
  },
};

// MARK: - Events

/** Server-sent events from a fetch body. Comment lines (pings) are skipped. */
export async function* readTurnEvents(body: ReadableStream<Uint8Array>): AsyncGenerator<TurnEvent> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += decoder.decode(value, { stream: true });
    for (const block of takeBlocks()) {
      const parsed = parseEvent(block);
      if (parsed) yield parsed;
    }
  }

  function takeBlocks(): string[] {
    const blocks: string[] = [];
    for (let end = buffer.indexOf("\n\n"); end >= 0; end = buffer.indexOf("\n\n")) {
      blocks.push(buffer.slice(0, end));
      buffer = buffer.slice(end + 2);
    }
    return blocks;
  }
}

export function parseEvent(block: string): TurnEvent | null {
  const lines = block.split("\n").filter((line) => !line.startsWith(":"));
  const event = lines.find((line) => line.startsWith("event:"))?.slice(6).trim();
  const data = lines
    .filter((line) => line.startsWith("data:"))
    .map((line) => line.slice(5).trim())
    .join("\n");
  if (!event || !data) return null;
  return { event, data: JSON.parse(data) } as TurnEvent;
}
