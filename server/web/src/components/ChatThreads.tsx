import { ChatCircleTextIcon } from "@phosphor-icons/react/dist/icons/ChatCircleText";
import { MagnifyingGlassIcon } from "@phosphor-icons/react/dist/icons/MagnifyingGlass";
import { NotePencilIcon } from "@phosphor-icons/react/dist/icons/NotePencil";
import { PhoneIncomingIcon } from "@phosphor-icons/react/dist/icons/PhoneIncoming";
import { PhoneOutgoingIcon } from "@phosphor-icons/react/dist/icons/PhoneOutgoing";
import { VoicemailIcon } from "@phosphor-icons/react/dist/icons/Voicemail";
import { XIcon } from "@phosphor-icons/react/dist/icons/X";
import { useState, type ComponentType } from "react";
import { Link } from "react-router";
import type { ChatHit, ChatThread, ChatThreads as Threads, ThreadOrigin } from "../lib/chat-api.ts";
import { dayLabel, localDay, monthLabel, originLabel, snippetParts, threadDay, threadTitle, timeLabel, weekLabel } from "../lib/chat.ts";

// MARK: - Threads

/** You called WatchTalk: a call going out from you; WatchTalk rang: one coming in. */
export const ORIGIN_ICONS: Record<ThreadOrigin, ComponentType<{ size?: number; "aria-hidden"?: boolean }>> = {
  chat: ChatCircleTextIcon,
  watch: PhoneOutgoingIcon,
  ring: PhoneIncomingIcon,
  voicemail: VoicemailIcon,
};

/** "New chat", the search box and its hits, and the threads by month and week of their last message. */
export function ChatThreads({ threads, hits, searching, query, onQuery, current, today }: {
  threads: Threads | undefined;
  hits: ChatHit[] | undefined;
  searching: boolean;
  query: string;
  onQuery: (query: string) => void;
  /** The thread open on the right, or null for a new chat. */
  current: number | null;
  today: string;
}) {
  const timeZone = threads?.time_zone;
  // A month the reader opened or closed stays that way; the others follow the newest month and a search.
  const [chosen, setChosen] = useState<Record<string, boolean>>({});
  const matching = threads?.matching ? new Set(threads.matching) : null;
  const hitThreads = new Set(hits?.map((hit) => hit.thread_id) ?? []);
  const shown = (thread: ChatThread) => !matching || matching.has(thread.id) || hitThreads.has(thread.id);
  const months = (threads?.months ?? [])
    .map((month) => ({ ...month, weeks: month.weeks.map((week) => ({ ...week, threads: week.threads.filter(shown) })).filter((week) => week.threads.length) }))
    .filter((month) => month.weeks.length);
  const byId = new Map((threads?.months ?? []).flatMap((m) => m.weeks.flatMap((w) => w.threads.map((t) => [t.id, t] as const))));

  return (
    <nav className="chat-contents" aria-label="Chat threads">
      <div className="chat-contents-bar">
        <form className="chat-search" role="search" onSubmit={(event) => event.preventDefault()}>
          <MagnifyingGlassIcon size={15} aria-hidden />
          <input
            type="search"
            value={query}
            placeholder="Search chats and calls"
            aria-label="Search chats and calls"
            onChange={(event) => onQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Escape") onQuery("");
            }}
          />
          {query ? (
            <button type="button" className="chat-search-clear" aria-label="Clear the search" onClick={() => onQuery("")}>
              <XIcon size={13} aria-hidden />
            </button>
          ) : null}
        </form>
        <Link to="/chat/new" className="chat-new" aria-current={current === null ? "page" : undefined}>
          <NotePencilIcon size={15} aria-hidden />
          New chat
        </Link>
      </div>

      <div className="chat-contents-scroll">
        {query.trim() ? (
          <section className="chat-hits" aria-label="Messages that match">
            <h2 className="chat-contents-heading">Messages</h2>
            {searching && !hits ? <p className="chat-contents-note">Searching…</p> : null}
            {hits && hits.length === 0 ? <p className="chat-contents-note">No message has these words.</p> : null}
            <ul>
              {hits?.map((hit) => (
                <li key={hit.id}>
                  <Link className="chat-hit" to={`/chat/${hit.thread_id}?at=${hit.id}`}>
                    <span className="chat-hit-when">
                      {hit.role === "user" ? "You" : "WatchTalk"}
                      {hit.source === "spoken" ? " on a call" : hit.source === "voicemail" ? " in a voicemail" : ""},{" "}
                      {dayLabel(localDay(hit.at, timeZone), today)} {timeLabel(hit.at, timeZone)}
                      {byId.get(hit.thread_id) ? <> in {threadTitle(byId.get(hit.thread_id))}</> : null}
                    </span>
                    <span className="chat-hit-text">
                      {snippetParts(hit.snippet).map((part, index) => (part.match ? <mark key={index}>{part.text}</mark> : <span key={index}>{part.text}</span>))}
                    </span>
                  </Link>
                </li>
              ))}
            </ul>
            {months.length ? <h2 className="chat-contents-heading">Threads</h2> : null}
          </section>
        ) : null}

        {threads && threads.months.length === 0 ? <p className="chat-contents-note">Your chats and Watch calls appear here.</p> : null}

        {months.map((month, monthIndex) => {
          const open = chosen[month.month] ?? (monthIndex === 0 || Boolean(query.trim()) || month.weeks.some((w) => w.threads.some((t) => t.id === current)));
          return (
            <details key={month.month} className="chat-month" open={open}>
              <summary
                onClick={(event) => {
                  event.preventDefault();
                  setChosen({ ...chosen, [month.month]: !open });
                }}
              >
                {monthLabel(month.month)}
              </summary>
              {month.weeks.map((week) => (
                <section key={week.week} className="chat-week" aria-label={weekLabel(week.week)}>
                  <h3>{weekLabel(week.week)}</h3>
                  <ol>
                    {week.threads.map((thread) => (
                      <li key={thread.id}>
                        <ThreadLink thread={thread} current={thread.id === current} today={today} timeZone={timeZone} />
                      </li>
                    ))}
                  </ol>
                </section>
              ))}
            </details>
          );
        })}
      </div>
    </nav>
  );
}

function ThreadLink({ thread, current, today, timeZone }: { thread: ChatThread; current: boolean; today: string; timeZone?: string | null }) {
  const Icon = ORIGIN_ICONS[thread.origin];
  return (
    <Link to={`/chat/${thread.id}`} className="chat-topic-link" data-state={thread.state} aria-current={current ? "page" : undefined}>
      <span className="chat-topic-line">
        <span className="chat-topic-origin" title={originLabel(thread.origin)}>
          <Icon size={13} aria-hidden />
        </span>
        <span className="chat-topic-title">{threadTitle(thread)}</span>
        {thread.call ? (
          <span className="chat-topic-call" data-call={thread.call}>{thread.call === "ringing" ? "Ringing" : "On a call"}</span>
        ) : (
          <span className="chat-topic-day">{threadDay(thread, today, timeZone)}</span>
        )}
      </span>
      {thread.summary ? <span className="chat-topic-summary">{thread.summary}</span> : null}
    </Link>
  );
}
