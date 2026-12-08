import { Collapsible } from "@cloudflare/kumo/components/collapsible";
import { ArrowLeftIcon } from "@phosphor-icons/react/dist/icons/ArrowLeft";
import { ChatCircleTextIcon } from "@phosphor-icons/react/dist/icons/ChatCircleText";
import { useQuery } from "@tanstack/react-query";
import { useCallback, type ReactNode } from "react";
import { Link, useParams } from "react-router";
import { Info } from "../components/Info.tsx";
import { LimitKey, QualityChart } from "../components/QualityChart.tsx";
import { StageBar, StageTable } from "../components/StageBar.tsx";
import { EmptyState, ErrorState, LoadingState, Panel } from "../components/State.tsx";
import { api, type CallData } from "../lib/api.ts";
import { chatApi } from "../lib/chat-api.ts";
import { commitTitle } from "../lib/commits.ts";
import { repliesOption, type ChartTheme } from "../lib/chart-options.ts";
import { filterLabel, formatCount, formatDateTime, formatDuration, formatMs, formatSeconds, routeName, watchValue, words } from "../lib/format.ts";
import type { Term } from "../lib/glossary.ts";
import { queryKeys } from "../lib/query-keys.ts";

// MARK: - Call

export function CallPage() {
  const { id = "" } = useParams();
  const query = useQuery({ queryKey: queryKeys.calls.detail(id), queryFn: () => api.call(id) });
  return (
    <div className="page">
      <Link to="/" className="back-link"><ArrowLeftIcon size={14} aria-hidden /> Calls</Link>
      {query.error ? (
        <div className="panel tall"><ErrorState error={query.error} onRetry={() => void query.refetch()} /></div>
      ) : !query.data ? (
        <div className="panel tall"><LoadingState label="Loading the call" /></div>
      ) : (
        <CallView data={query.data} sessionId={id} />
      )}
    </div>
  );
}

const SOURCES: Record<string, string> = { watch: "Watch call", testclient: "Test client call", benchmark: "Benchmark session" };
const ENDINGS: Record<string, string> = { client_requested: "you hung up", server_shutdown: "the server stopped", max_duration: "it reached the time limit" };

/** the chat thread that kept what was said on this call, when it has one. */
function CallThreadLink({ sessionId }: { sessionId: string }) {
  const thread = useQuery({ queryKey: queryKeys.chat.callThread(sessionId), queryFn: () => chatApi.callThread(sessionId) });
  if (!thread.data) return null;
  return (
    <Link to={`/chat/${thread.data}`} className="call-thread-link">
      <ChatCircleTextIcon size={15} aria-hidden /> What was said
    </Link>
  );
}

function CallView({ data, sessionId }: { data: CallData; sessionId: string }) {
  const { call, targets } = data;
  const { turns, tags, metrics } = call;
  const ending = call.end_reason ? (ENDINGS[call.end_reason] ?? words(call.end_reason).toLowerCase()) : "not recorded";
  const slow = call.replies_ms?.filter((ms) => ms >= targets.watch.p90_ms).length;
  return (
    <>
      <div className="page-bar">
        <div>
          <h1 className="page-title">{formatDateTime(call.started, data.time_zone)}</h1>
          <span className="page-context">{SOURCES[call.source] ?? call.source}, {formatDuration(call.duration_s)}. It ended because {ending}.</span>
        </div>
        <CallThreadLink sessionId={sessionId} />
      </div>

      <dl className="stat-strip panel">
        <Stat label="Answered" term="answered" data={data} value={`${formatCount(turns.answered)} of ${formatCount(turns.model_turns)}`} note="turns got a reply" />
        <Stat
          label="Slow replies"
          term="speed"
          data={data}
          value={slow === undefined ? "–" : `${formatCount(slow)} of ${formatCount(call.reply_count)}`}
          note={slow === undefined ? "Not timed one by one" : `took ${formatSeconds(targets.watch.p90_ms)} or longer`}
        />
        <Stat label="Tool errors" term="toolErrors" data={data} value={formatCount(turns.tool_errors)} note={`in ${formatCount(turns.tool_calls)} tool calls`} />
      </dl>

      <Panel
        title="Wait for each reply"
        info={<Info term="replyBars" targets={targets} />}
        note={call.replies_ms?.length ? <LimitKey>Goal, under {formatSeconds(targets.watch.p90_ms)}</LimitKey> : undefined}
      >
        <Replies data={data} />
      </Panel>

      <Panel title="Where the time went" info={<Info term="stages" targets={targets} />}>
        {Object.keys(call.stages).length ? (
          <>
            <StageBar stages={call.stages} />
            <StageTable stages={call.stages} />
          </>
        ) : (
          <div className="short"><EmptyState title="Not split">This call is from before the server timed each step.</EmptyState></div>
        )}
      </Panel>

      <Details title="What happened to each turn">
        <Facts
          rows={[
            ["Answered", formatCount(turns.answered)],
            ["Stopped before answering", formatCount(turns.false_cancels), <Info key="i" term="stopped" targets={targets} />],
            ["No reply came", formatCount(turns.unanswered)],
            ["Interrupted while speaking", formatCount(turns.cut_off), <Info key="i" term="interrupted" targets={targets} />],
            ["Cut short by hanging up (not counted)", formatCount(turns.unfinished)],
            ["Agent errors", formatCount(turns.agent_errors)],
          ]}
        />
      </Details>
      <Details title="Session details">
        <Facts
          rows={[
            ["Session id", call.session_id],
            ["Profile", call.profile, <Info key="i" term="profile" targets={targets} />],
            ["Model", filterLabel("model", call.model), <Info key="i" term="model" targets={targets} />],
            ["Speech to text", tags["stt"]],
            ["Text to speech", tags["tts"]],
            ["Server commit", [filterLabel("server_sha", call.server_sha), commitTitle(call.server_sha)].filter(Boolean).join(", ") + (call.imported ? " (from the server log)" : ""), <Info key="i" term="commit" targets={targets} />],
            ["Route", routeName(call.route), <Info key="i" term="route" targets={targets} />],
            ["Voice", tags["voice"]],
            ["Codec", tags["codec"]],
            ["Started by", tags["origin"] === "ring" ? "The server's ring" : tags["origin"] ? "The Watch" : undefined],
            ["Device", [tags["device_model"], tags["platform"], tags["os_version"]].filter(Boolean).join(" ") || undefined],
            ["App version", tags["app_version"]],
            ["Ended by", tags["ended_by"]],
            ["End reason", tags["end_reason"]],
            ["Close code", metrics["close_code"] === undefined ? undefined : String(metrics["close_code"])],
            ["Interruptions", countOf(metrics["interruptions"])],
            ["Resumes", countOf(metrics["resumes"])],
            ["Voice changes", countOf(metrics["voice_changes"])],
          ]}
        />
      </Details>
      <Details title="Watch counters" info={<Info term="counters" targets={targets} />}>
        {Object.keys(call.watch).length ? (
          <Facts rows={Object.entries(call.watch).map(([key, value]) => [words(key), watchValue(key, value)])} />
        ) : (
          <div className="short"><EmptyState title="No counters">The Watch sends them when it hangs up itself.</EmptyState></div>
        )}
      </Details>
    </>
  );
}

const countOf = (value: number | undefined) => (value === undefined ? undefined : formatCount(value));

function Stat({ label, term, data, value, note }: { label: string; term: Term; data: CallData; value: string; note: string }) {
  return (
    <div className="stat">
      <dt>{label}<Info term={term} targets={data.targets} /></dt>
      <dd>{value}</dd>
      <dd className="stat-note">{note}</dd>
    </div>
  );
}

function Details({ title, info, children }: { title: string; info?: ReactNode; children: ReactNode }) {
  return (
    <section className="panel details">
      <Collapsible.Root>
        <div className="details-head">
          <Collapsible.DefaultTrigger>{title}</Collapsible.DefaultTrigger>
          {info}
        </div>
        <Collapsible.Panel>{children}</Collapsible.Panel>
      </Collapsible.Root>
    </section>
  );
}

// MARK: - Replies

function Replies({ data }: { data: CallData }) {
  const { call, targets } = data;
  const replies = call.replies_ms;
  const build = useCallback(
    (theme: ChartTheme) => repliesOption(replies ?? [], call.replies_in_order, targets, theme),
    [replies, call.replies_in_order, targets],
  );
  if (call.reply_count === 0) return <div className="short"><EmptyState title="No replies">No turn of this call got a spoken reply.</EmptyState></div>;
  if (!replies) {
    return (
      <div className="short">
        <EmptyState title={`Typical wait ${formatSeconds(call.p50_ms)}, slowest ${formatSeconds(call.max_ms)}`}>
          This call is from before each reply was timed. Importing its server log with --fill-replies adds the times.
        </EmptyState>
      </div>
    );
  }
  return (
    <>
      <QualityChart build={build} height={240} describe={`Wait for ${replies.length} replies. The same numbers are listed below.`} />
      <ol className="reply-list" data-ordered={call.replies_in_order || undefined}>
        {replies.map((ms, index) => (
          <li key={index} data-over={ms >= targets.watch.p90_ms || undefined} title={formatMs(ms)}>{formatSeconds(ms)}</li>
        ))}
      </ol>
      {call.replies_in_order ? null : <p className="panel-foot">The order of these replies was not recorded.</p>}
    </>
  );
}

// MARK: - Facts

function Facts({ rows }: { rows: [string, string | undefined, ReactNode?][] }) {
  return (
    <dl className="facts">
      {rows.map(([label, value, info]) =>
        value ? (
          <div key={label}>
            <dt>{label}{info}</dt>
            <dd>{value}</dd>
          </div>
        ) : null,
      )}
    </dl>
  );
}
