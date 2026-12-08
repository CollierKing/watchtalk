import { Button } from "@cloudflare/kumo/components/button";
import { ArrowDownIcon } from "@phosphor-icons/react/dist/icons/ArrowDown";
import { PaperPlaneRightIcon } from "@phosphor-icons/react/dist/icons/PaperPlaneRight";
import { PhoneCallIcon } from "@phosphor-icons/react/dist/icons/PhoneCall";
import { StopIcon } from "@phosphor-icons/react/dist/icons/Stop";
import { VoicemailIcon } from "@phosphor-icons/react/dist/icons/Voicemail";
import { keepPreviousData, useInfiniteQuery, useMutation, useQuery, useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";
import { ORIGIN_ICONS, ChatThreads } from "../components/ChatThreads.tsx";
import { TurnDetails } from "../components/ChatReply.tsx";
import { ErrorState, LoadingState } from "../components/State.tsx";
import { chatApi, readTurnEvents, type CallState, type ChatMessage, type ChatPage as Page, type ChatState, type ChatStep, type PageCursor } from "../lib/chat-api.ts";
import { eventText, localDay, originLabel, threadItems, threadTitle, timeLabel, withStep } from "../lib/chat.ts";
import { queryKeys } from "../lib/query-keys.ts";

// MARK: - Chat

const PAGE_SIZE = 50;
/** How close to the bottom still counts as reading the newest messages. */
const BOTTOM_SLACK = 80;
const HIGHLIGHT_MS = 2400;
const SEARCH_DELAY_MS = 250;
/** How often the open page asks whether a call or a reply is going on. */
const STATUS_MS = 3_000;
/** How often a thread whose call is going on asks for its newest words. */
const CALL_MESSAGES_MS = 2_000;
const THREADS_MS = 15_000;

/** The turn being answered now, as its events arrive. */
interface LiveTurn {
  /** Null until the server names the thread a first message started. */
  threadId: number | null;
  asked: string;
  user: ChatMessage | null;
  steps: ChatStep[];
  text: string;
}

function useDebounced(value: string, ms: number): string {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    const timer = window.setTimeout(() => setSettled(value), ms);
    return () => window.clearTimeout(timer);
  }, [value, ms]);
  return settled;
}

/** `/chat` opens the thread with the latest message; `/chat/new` a new chat; `/chat/<id>?at=<message>` a thread. */
export function ChatPage() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { threadId: param } = useParams();
  const threadId = param && param !== "new" ? Number(param) || null : null;
  const [query, setQuery] = useState("");
  const search = useDebounced(query.trim(), SEARCH_DELAY_MS);
  const [live, setLive] = useState<LiveTurn | null>(null);
  const [sendError, setSendError] = useState<string | null>(null);
  const liveUser = useRef<ChatMessage | null>(null);
  const opened = useRef(false);

  // The first ask tells the server the page opened (it readies the model); later ones only read.
  const state = useQuery({
    queryKey: queryKeys.chat.state,
    queryFn: () => {
      if (opened.current) return chatApi.status();
      opened.current = true;
      return chatApi.open();
    },
    refetchInterval: STATUS_MS,
  });
  const timeZone = state.data?.time_zone;
  const calls = state.data?.calls;
  const callsKey = JSON.stringify(calls ?? {});
  const threads = useQuery({
    queryKey: queryKeys.chat.threads(search),
    queryFn: () => chatApi.threads(search),
    placeholderData: keepPreviousData,
    refetchInterval: THREADS_MS,
  });
  const hits = useQuery({
    queryKey: queryKeys.chat.search(search),
    queryFn: () => chatApi.search(search),
    enabled: search.length > 0,
  });
  const today = localDay(new Date().toISOString(), timeZone);

  // `/chat` goes to the newest thread, or a new chat when there is none.
  useEffect(() => {
    if (param || !state.data) return;
    void navigate(state.data.newest ? `/chat/${state.data.newest}` : "/chat/new", { replace: true });
  }, [param, state.data, navigate]);

  // A call ringing, starting or ending changes the list.
  useEffect(() => {
    void queryClient.invalidateQueries({ queryKey: queryKeys.chat.threadsAll });
  }, [callsKey, queryClient]);

  // MARK: Turns

  const settle = useCallback(
    (reply: ChatMessage) => {
      const user = liveUser.current;
      queryClient.setQueryData<InfiniteData<Page, PageCursor>>(queryKeys.chat.messages(reply.thread_id, null), (data) => {
        if (!data) return data;
        const last = data.pages.at(-1);
        if (!last || last.has_newer) return data;
        const known = new Set(last.messages.map((m) => m.id));
        const added = [user, reply].filter((m): m is ChatMessage => m !== null && !known.has(m.id));
        return { ...data, pages: [...data.pages.slice(0, -1), { ...last, messages: [...last.messages, ...added] }] };
      });
      liveUser.current = null;
      setLive(null);
      void queryClient.invalidateQueries({ queryKey: queryKeys.chat.threadsAll });
    },
    [queryClient],
  );

  const follow = useCallback(
    async (response: Response, fromNewChat: boolean) => {
      let finished = false;
      try {
        for await (const event of readTurnEvents(response.body!)) {
          if (event.event === "user") {
            const message = event.data.message;
            liveUser.current = message;
            setLive((turn) => ({ ...(turn ?? { asked: message.text, steps: [], text: "" }), threadId: message.thread_id, user: message }));
            void queryClient.invalidateQueries({ queryKey: queryKeys.chat.threadsAll });
            if (fromNewChat) void navigate(`/chat/${message.thread_id}`, { replace: true });
          } else if (event.event === "step") {
            setLive((turn) => (turn ? { ...turn, steps: withStep(turn.steps, event.data) } : turn));
          } else if (event.event === "text") {
            setLive((turn) => (turn ? { ...turn, text: turn.text + event.data.text } : turn));
          } else if (event.event === "done") {
            finished = true;
            settle(event.data.message);
          }
        }
      } catch {
        // The stream broke: the turn goes on on the server and its reply is saved.
      }
      if (!finished) {
        liveUser.current = null;
        setLive(null);
        void queryClient.invalidateQueries({ queryKey: ["chat", "messages"] });
      }
    },
    [queryClient, settle, navigate],
  );

  // A turn already running when the page opens (another tab, a reload) is followed too.
  useEffect(() => {
    const controller = new AbortController();
    void chatApi
      .live(controller.signal)
      .then((response) => {
        if (response) void follow(response, false);
      })
      .catch(() => undefined);
    return () => controller.abort();
  }, [follow]);

  const send = async (text: string): Promise<boolean> => {
    setSendError(null);
    setLive({ threadId, asked: text, user: null, steps: [], text: "" });
    try {
      const response = await chatApi.sendMessage(text, threadId, new AbortController().signal);
      void follow(response, threadId === null);
      return true;
    } catch (error) {
      setLive(null);
      setSendError(error instanceof Error ? error.message : "The message was not sent.");
      return false;
    }
  };

  // MARK: Page

  if (state.isError) return <ErrorState error={state.error} onRetry={() => void state.refetch()} />;

  return (
    <div className="chat-layout">
      <ChatThreads
        threads={threads.data}
        hits={search ? hits.data?.hits : undefined}
        searching={hits.isFetching}
        query={query}
        onQuery={setQuery}
        current={threadId}
        today={today}
      />
      {param ? (
        <ThreadView
          key={threadId ?? "new"}
          threadId={threadId}
          state={state.data}
          live={live && live.threadId === threadId ? live : null}
          busy={live !== null}
          onSend={send}
          sendError={sendError}
          today={today}
        />
      ) : (
        <section className="chat-main">
          <LoadingState label="Opening the newest chat" />
        </section>
      )}
    </div>
  );
}

// MARK: - Thread

function ThreadView({ threadId, state, live, busy, onSend, sendError, today }: {
  threadId: number | null;
  state: ChatState | undefined;
  /** This thread's turn being answered now. */
  live: LiveTurn | null;
  /** A turn is being answered, in this thread or another. */
  busy: boolean;
  onSend: (text: string) => Promise<boolean>;
  sendError: string | null;
  today: string;
}) {
  const queryClient = useQueryClient();
  const [params, setParams] = useSearchParams();
  const anchor = Number(params.get("at")) || null;
  const timeZone = state?.time_zone;
  const call: CallState | undefined = threadId !== null ? state?.calls[String(threadId)] : undefined;
  const [draft, setDraft] = useState("");
  const [highlight, setHighlight] = useState<number | null>(null);
  const [awayFromBottom, setAwayFromBottom] = useState(false);
  const [callError, setCallError] = useState<string | null>(null);

  const scroller = useRef<HTMLDivElement>(null);
  const topSentinel = useRef<HTMLDivElement>(null);
  const bottomSentinel = useRef<HTMLDivElement>(null);
  const nearBottom = useRef(true);
  const restoreFromBottom = useRef<number | null>(null);
  const placed = useRef<number | null | "latest">(null);
  const composer = useRef<HTMLTextAreaElement>(null);

  const thread = useQuery({
    queryKey: [...queryKeys.chat.threadsAll, "one", threadId],
    queryFn: () => chatApi.thread(threadId!),
    enabled: threadId !== null,
    refetchInterval: THREADS_MS,
  });
  const pages = useInfiniteQuery({
    queryKey: queryKeys.chat.messages(threadId ?? 0, anchor),
    queryFn: ({ pageParam }) => chatApi.page(threadId!, pageParam, PAGE_SIZE),
    enabled: threadId !== null,
    initialPageParam: (anchor ? { around: anchor } : {}) as PageCursor,
    getPreviousPageParam: (first: Page): PageCursor | undefined => (first.has_older && first.messages[0] ? { before: first.messages[0].id } : undefined),
    getNextPageParam: (last: Page): PageCursor | undefined => {
      const newest = last.messages.at(-1);
      return last.has_newer && newest ? { after: newest.id } : undefined;
    },
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    // While the thread's call goes on, its words arrive as they are said.
    refetchInterval: call && !anchor ? CALL_MESSAGES_MS : false,
  });

  // The call ended: its last words and the end line.
  const hadCall = useRef(call);
  const { refetch } = pages;
  useEffect(() => {
    if (hadCall.current && !call && !anchor) void refetch();
    hadCall.current = call;
  }, [call, anchor, refetch]);

  const messages = useMemo(() => {
    const seen = new Set<number>();
    return (pages.data?.pages ?? []).flatMap((page) => page.messages).filter((m) => !seen.has(m.id) && Boolean(seen.add(m.id)));
  }, [pages.data]);
  const atNewest = threadId === null || (pages.isSuccess && !pages.hasNextPage);
  const items = useMemo(() => threadItems(messages, today, timeZone), [messages, today, timeZone]);
  // A first message's thread loads with the message in it: the live turn no longer shows its own copy.
  const liveAsked = live && !(live.user && messages.some((m) => m.id === live.user!.id)) ? live.asked : null;

  // MARK: Scrolling

  const scrollToBottom = useCallback(() => {
    const element = scroller.current;
    if (element) element.scrollTop = element.scrollHeight;
  }, []);

  const showMessage = useCallback((id: number) => {
    const element = document.getElementById(`chat-message-${id}`);
    if (!element) return false;
    // At once: a smooth scroll would still be moving when older messages are added above it, which cancels it.
    element.scrollIntoView({ block: "center" });
    setHighlight(id);
    return true;
  }, []);

  // The first page of an anchor: the newest at the bottom, or the message asked for in the middle.
  useLayoutEffect(() => {
    if (!pages.isSuccess) return;
    const want = anchor ?? "latest";
    if (placed.current === want) return;
    placed.current = want;
    if (anchor) showMessage(anchor);
    else scrollToBottom();
  }, [pages.isSuccess, anchor, showMessage, scrollToBottom]);

  // Older messages added above keep the view where it was; new ones at the bottom are followed.
  useLayoutEffect(() => {
    const element = scroller.current;
    if (!element) return;
    if (restoreFromBottom.current !== null) {
      element.scrollTop = element.scrollHeight - restoreFromBottom.current;
      restoreFromBottom.current = null;
    } else if (nearBottom.current && atNewest) {
      element.scrollTop = element.scrollHeight;
    }
  }, [messages, live, atNewest]);

  useEffect(() => {
    if (highlight === null) return;
    const timer = window.setTimeout(() => setHighlight(null), HIGHLIGHT_MS);
    return () => window.clearTimeout(timer);
  }, [highlight]);

  const { fetchPreviousPage, fetchNextPage, hasPreviousPage, hasNextPage, isFetchingPreviousPage, isFetchingNextPage } = pages;
  useEffect(() => {
    const root = scroller.current;
    if (!root) return;
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (!entry.isIntersecting) continue;
          if (entry.target === topSentinel.current && hasPreviousPage && !isFetchingPreviousPage) {
            restoreFromBottom.current = root.scrollHeight - root.scrollTop;
            void fetchPreviousPage();
          }
          if (entry.target === bottomSentinel.current && hasNextPage && !isFetchingNextPage) void fetchNextPage();
        }
      },
      { root, rootMargin: "600px 0px" },
    );
    if (topSentinel.current) observer.observe(topSentinel.current);
    if (bottomSentinel.current) observer.observe(bottomSentinel.current);
    return () => observer.disconnect();
  }, [fetchPreviousPage, fetchNextPage, hasPreviousPage, hasNextPage, isFetchingPreviousPage, isFetchingNextPage, pages.isSuccess]);

  const onScroll = () => {
    const element = scroller.current;
    if (!element) return;
    nearBottom.current = element.scrollHeight - element.scrollTop - element.clientHeight < BOTTOM_SLACK;
    setAwayFromBottom(!nearBottom.current || !atNewest);
  };

  const toNewest = () => {
    if (anchor) {
      nearBottom.current = true;
      setParams({});
    } else {
      scrollToBottom();
    }
  };

  // MARK: Sending and calling

  const unavailable = state ? !state.available : false;
  const callMe = useMutation({
    mutationFn: () => chatApi.call(threadId!),
    onMutate: () => setCallError(null),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: queryKeys.chat.state }),
    onError: (error) => setCallError(error instanceof Error ? error.message : "The Watch was not rung."),
  });
  const callBlocked =
    threadId === null ? "Send a message first." :
    unavailable ? "This server's profile does not run the agent." :
    state && !state.can_call ? "This server cannot ring the Watch: push is not set up, or no Watch has registered." :
    busy || state?.running ? "Wait for WatchTalk to finish answering." :
    null; // prettier-ignore

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    const text = draft.trim();
    if (!text || busy || call) return;
    if (anchor) setParams({});
    nearBottom.current = true;
    void onSend(text).then((sent) => {
      if (sent) setDraft("");
    });
  };

  const onComposerKey = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) onSubmit(event);
  };

  useLayoutEffect(() => {
    const element = composer.current;
    if (!element) return;
    element.style.height = "auto";
    element.style.height = `${Math.min(element.scrollHeight + 2, 200)}px`;
    element.style.overflowY = element.scrollHeight + 2 > 200 ? "auto" : "hidden";
  }, [draft]);

  const OriginIcon = thread.data ? ORIGIN_ICONS[thread.data.origin] : null;

  return (
    <section className="chat-main" aria-label={threadId === null ? "New chat" : threadTitle(thread.data)}>
      <header className="chat-head">
        <div className="chat-head-title">
          {OriginIcon ? <OriginIcon size={16} aria-hidden /> : null}
          <h1>{threadId === null ? "New chat" : thread.data ? threadTitle(thread.data) : "…"}</h1>
          {thread.data ? <span className="chat-head-origin">{originLabel(thread.data.origin)}</span> : null}
        </div>
        {call ? (
          <span className="chat-call-state" data-call={call} role="status">
            <PhoneCallIcon size={14} aria-hidden />
            {call === "ringing" ? "Ringing your Watch…" : "On a call"}
          </span>
        ) : (
          <Button
            type="button"
            variant="secondary"
            icon={PhoneCallIcon}
            disabled={Boolean(callBlocked) || callMe.isPending}
            title={callBlocked ?? "Ring your Watch and go on with this chat by voice"}
            onClick={() => callMe.mutate()}
          >
            Call me
          </Button>
        )}
        {callError ? <p className="chat-call-error" role="alert">{callError}</p> : null}
      </header>

      <div className="chat-scroll" ref={scroller} onScroll={onScroll}>
        <div className="chat-thread">
          <div ref={topSentinel} className="chat-sentinel" />
          {pages.isFetchingPreviousPage ? <p className="chat-loading">Loading earlier messages…</p> : null}
          {threadId !== null && pages.isPending ? <LoadingState label="Loading the chat" /> : null}
          {pages.isError ? <ErrorState error={pages.error} onRetry={() => void pages.refetch()} /> : null}
          {threadId === null && !live ? (
            <div className="chat-empty">
              <h2>Chat with WatchTalk</h2>
              <p>Same agent and tools as your Watch calls. Ask about your meals, workouts, todos, chores or the weather, or have it log something. Use Call me to go on by voice.</p>
            </div>
          ) : null}
          {items.map((item) => {
            if (item.kind === "day") return <h2 key={item.key} className="chat-day">{item.label}</h2>;
            return <MessageView key={item.key} message={item.message} timeZone={timeZone} highlighted={item.message.id === highlight} />;
          })}
          {live && atNewest ? <LiveView turn={live} asked={liveAsked} /> : null}
          <div ref={bottomSentinel} className="chat-sentinel" />
          {pages.isFetchingNextPage ? <p className="chat-loading">Loading later messages…</p> : null}
        </div>
      </div>

      {awayFromBottom || (pages.isSuccess && !atNewest) ? (
        <button type="button" className="chat-newest" onClick={toNewest}>
          <ArrowDownIcon size={14} weight="bold" aria-hidden />
          Newest
        </button>
      ) : null}

      <form className="chat-composer" onSubmit={onSubmit}>
        {sendError ? <p className="chat-send-error" role="alert">{sendError}</p> : null}
        {unavailable ? <p className="chat-send-error">This server's profile does not run the agent, so chat is off.</p> : null}
        <div className="chat-composer-row">
          <textarea
            ref={composer}
            rows={1}
            value={draft}
            placeholder={
              call === "ringing" ? "Ringing your Watch. You can type again if you don't answer." :
              call ? "The call is going on. You can type again once it ends." :
              "Message WatchTalk"
            } // prettier-ignore
            aria-label="Message WatchTalk"
            disabled={unavailable || Boolean(call)}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={onComposerKey}
          />
          {live ? (
            <Button type="button" variant="secondary" icon={StopIcon} onClick={() => void chatApi.stop()}>
              Stop
            </Button>
          ) : (
            <Button type="submit" variant="primary" icon={PaperPlaneRightIcon} disabled={!draft.trim() || unavailable || busy || Boolean(call)}>
              Send
            </Button>
          )}
        </div>
      </form>
    </section>
  );
}

// MARK: - Messages

function MessageView({ message, timeZone, highlighted }: { message: ChatMessage; timeZone?: string | null; highlighted: boolean }) {
  if (message.role === "event") {
    const session = message.text === "call_ended" ? message.meta?.["session_id"] : null;
    return (
      <p id={`chat-message-${message.id}`} className="chat-event" data-event={message.text}>
        <PhoneCallIcon size={13} aria-hidden />
        <span>{eventText(message)}</span>
        <time dateTime={message.at}>{timeLabel(message.at, timeZone)}</time>
        {typeof session === "string" ? <Link to={`/calls/${session}`}>Call details</Link> : null}
      </p>
    );
  }
  return (
    <article
      id={`chat-message-${message.id}`}
      className="chat-message"
      data-role={message.role}
      data-source={message.source ?? undefined}
      data-highlighted={highlighted || undefined}
      aria-label={message.role === "user" ? "You" : "WatchTalk"}
    >
      <time className="chat-time" dateTime={message.at}>
        {timeLabel(message.at, timeZone)}
      </time>
      {message.source === "voicemail" ? (
        <span className="chat-source">
          <VoicemailIcon size={12} aria-hidden /> Voicemail
        </span>
      ) : null}
      {message.text ? <div className="chat-text">{message.text}</div> : null}
      {message.turn ? <TurnDetails turn={message.turn} /> : null}
    </article>
  );
}

function LiveView({ turn, asked }: { turn: LiveTurn; asked: string | null }) {
  const liveTurn = { id: 0, started: "", ended: null, ms: null, outcome: null, stats: {}, trace: null, steps: turn.steps };
  return (
    <>
      {asked !== null ? (
        <article className="chat-message" data-role="user" aria-label="You">
          <div className="chat-text">{asked}</div>
        </article>
      ) : null}
      <article className="chat-message" data-role="assistant" aria-label="WatchTalk" aria-live="polite" aria-busy="true">
        {turn.text ? <div className="chat-text">{turn.text}</div> : null}
        <TurnDetails turn={liveTurn} live />
      </article>
    </>
  );
}
