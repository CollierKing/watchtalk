import { Badge } from "@cloudflare/kumo/components/badge";
import { Button } from "@cloudflare/kumo/components/button";
import { Meter } from "@cloudflare/kumo/components/meter";
import { Switch } from "@cloudflare/kumo/components/switch";
import { Table } from "@cloudflare/kumo/components/table";
import { FunnelIcon } from "@phosphor-icons/react/dist/icons/Funnel";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useCallback, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { FilterSelect } from "../components/FilterSelect.tsx";
import { Guide, type Step } from "../components/Guide.tsx";
import { HeadlineRow } from "../components/Headline.tsx";
import { Info } from "../components/Info.tsx";
import { LimitKey, QualityChart } from "../components/QualityChart.tsx";
import { ReleaseTag } from "../components/ReleaseTag.tsx";
import { ReplyBars } from "../components/ReplyBars.tsx";
import { EmptyState, ErrorState, LoadingState, Panel } from "../components/State.tsx";
import { VerdictMark } from "../components/VerdictMark.tsx";
import { api, FILTER_NAMES, type CallsData, type FilterName, type Filters, type Release, type Targets, type Week, type WeeksData } from "../lib/api.ts";
import { answerRateOption, releaseMarks, replyTimeOption, type ChartTheme } from "../lib/chart-options.ts";
import { useDetail } from "../lib/detail.ts";
import { filterLabel, formatCount, formatDateTime, formatDuration, formatMs, formatRate, formatSeconds, formatWeek, routeName } from "../lib/format.ts";
import type { Term } from "../lib/glossary.ts";
import { queryKeys } from "../lib/query-keys.ts";
import { callReleases, weekReleases } from "../lib/releases.ts";
import { lastJudged, SHORT_LABELS, weekHeadline } from "../lib/verdict.ts";

// MARK: - Calls

const PAGE = 20;
const CHART_WEEKS = 26;
const FILTERS: Record<FilterName, { title: string; term: Term }> = {
  profile: { title: "Profile", term: "profile" },
  server_sha: { title: "Server commit", term: "commit" },
  model: { title: "Model", term: "model" },
  route: { title: "Route", term: "route" },
};

function useFilters() {
  const [params, setParams] = useSearchParams();
  const filters: Filters = {};
  for (const name of FILTER_NAMES) {
    const value = params.get(name);
    if (value) filters[name] = value;
  }
  const limit = Math.max(PAGE, Number(params.get("show")) || 0);
  const change = (edit: (next: URLSearchParams) => void) =>
    setParams((current) => {
      const next = new URLSearchParams(current);
      edit(next);
      return next;
    }, { replace: true, preventScrollReset: true });
  return {
    filters,
    limit,
    setFilter: (name: FilterName, value: string) => change((next) => { next.delete("show"); if (value) next.set(name, value); else next.delete(name); }),
    clear: () => change((next) => { for (const name of [...FILTER_NAMES, "show"]) next.delete(name); }),
    more: () => change((next) => next.set("show", String(limit + PAGE))),
  };
}

function guideSteps(targets: Targets): Step[] {
  return [
    { title: "What this page is for", text: "It tells you whether WatchTalk answers you and how fast, from your real Watch calls. Every call adds to its week, Monday to Sunday." },
    {
      title: "What success looks like",
      text: `Two goals, per week: WatchTalk answers ${targets.watch.answer_pct}% of your turns or more, and 9 in 10 replies start in under ${formatSeconds(targets.watch.p90_ms)}.`,
    },
    {
      title: "How to use it",
      text: `Read the top line. If a goal is missed, look at the calls below for orange bars or low answers and open one. If it says too early, make more calls: a week needs ${targets.min_week_turns} turns. After a server change, use Filters to compare commits.`,
    },
  ];
}

const GUIDE_TERMS: Term[] = ["turn", "answered", "speed", "typical", "judged", "baseline", "release", "stopped", "interrupted", "replyBars"];

export function CallsPage() {
  const { filters, setFilter, clear, limit, more } = useFilters();
  const filtered = Object.keys(filters).length;
  const [open, setOpen] = useState(filtered > 0);
  const [detail, setDetail] = useDetail();
  const weeks = useQuery({ queryKey: queryKeys.weeks.list(filters), queryFn: () => api.weeks(filters), placeholderData: keepPreviousData });
  const calls = useQuery({
    queryKey: queryKeys.calls.list(filters, limit),
    queryFn: () => api.calls(filters, limit),
    placeholderData: keepPreviousData,
  });
  const failed = weeks.error ?? calls.error;
  const targets = weeks.data?.targets ?? calls.data?.targets;

  return (
    <div className="page">
      <div className="page-bar">
        <div>
          <h1 className="page-title">Calls</h1>
          <span className="page-context">Does WatchTalk answer you, and how fast?</span>
        </div>
        {targets ? (
          <div className="page-tools">
            <Guide title="How to read Calls" steps={guideSteps(targets)} terms={GUIDE_TERMS} targets={targets} />
            <Button size="sm" variant="secondary" icon={FunnelIcon} aria-expanded={open} onClick={() => setOpen(!open)}>
              {filtered ? `Filters (${filtered})` : "Filters"}
            </Button>
          </div>
        ) : null}
      </div>
      {open && targets ? (
        <div className="filters" role="group" aria-label="Filters">
          {FILTER_NAMES.map((name) => (
            <FilterSelect
              key={name}
              label={FILTERS[name].title}
              info={<Info term={FILTERS[name].term} targets={targets} />}
              value={filters[name] ?? ""}
              options={calls.data?.filters[name] ?? []}
              optionLabel={(option) => filterLabel(name, option)}
              onChange={(value) => setFilter(name, value)}
            />
          ))}
          {filtered ? <Button size="sm" variant="ghost" onClick={clear}>Clear filters</Button> : null}
        </div>
      ) : null}
      {failed ? (
        <div className="panel tall"><ErrorState error={failed} onRetry={() => { void weeks.refetch(); void calls.refetch(); }} /></div>
      ) : !weeks.data || !calls.data ? (
        <div className="panel tall"><LoadingState label="Loading calls" /></div>
      ) : weeks.data.weeks.length === 0 ? (
        <div className="panel tall">
          {filtered ? (
            <EmptyState title="No calls match these filters">Choose other filters, or clear them.</EmptyState>
          ) : (
            <EmptyState title="No Watch calls yet">Call WatchTalk from the Watch. The call appears here a few seconds after it ends.</EmptyState>
          )}
        </div>
      ) : (
        <>
          <ThisWeek data={weeks.data} />
          <WeekCharts data={weeks.data} refreshing={weeks.isFetching} />
          <div className="section-bar">
            <Switch size="sm" label="More detail" checked={detail} onCheckedChange={setDetail} />
          </div>
          <Panel title="Weeks" info={<Info term="baseline" targets={weeks.data.targets} />} refreshing={weeks.isFetching} flush>
            <WeeksTable data={weeks.data} detail={detail} />
          </Panel>
          <Panel
            title="Each call"
            info={<Info term="replyBars" targets={weeks.data.targets} />}
            note={`${formatCount(calls.data.total)} ${calls.data.total === 1 ? "call" : "calls"}`}
            refreshing={calls.isFetching}
            flush
          >
            <CallsTable data={calls.data} releases={weeks.data.releases} detail={detail} />
            {calls.data.calls.length < calls.data.total ? (
              <div className="pager">
                <Button size="sm" variant="secondary" onClick={more}>Show more calls</Button>
              </div>
            ) : null}
          </Panel>
        </>
      )}
    </div>
  );
}

// MARK: - This week

function ThisWeek({ data }: { data: WeeksData }) {
  const { targets, weeks } = data;
  const week = weeks[weeks.length - 1]!;
  const headline = weekHeadline(week, targets);
  const waiting = headline.tone === "waiting";
  const last = waiting ? lastJudged(weeks) : undefined;
  const turns = week.turns.model_turns;
  return (
    <section className="panel" aria-label="Latest week">
      <HeadlineRow headline={headline} when={`Week of ${formatWeek(week.week, week.end)}`}>
        {waiting ? <Info term="judged" targets={targets} /> : null}
      </HeadlineRow>
      {waiting ? (
        <div className="progress">
          <Meter label="Turns so far" value={turns} max={targets.min_week_turns} customValue={`${formatCount(turns)} of ${targets.min_week_turns}`} />
          {last ? <p>Last result, week of {formatWeek(last.week, last.end)}: {weekHeadline(last, targets).text.toLowerCase()}.</p> : null}
        </div>
      ) : null}
      <div className="goals">
        <Goal
          title="Answers you"
          info={<Info term="answered" targets={targets} />}
          value={formatRate(week.answer_rate)}
          goal={`Goal: ${targets.watch.answer_pct}% or more`}
          note={`${formatCount(week.turns.answered)} of ${formatCount(turns)} turns got a reply`}
          week={week}
          measure="answer_verdict"
        />
        <Goal
          title="Starts quickly"
          info={<Info term="speed" targets={targets} />}
          value={formatSeconds(week.p90_ms)}
          goal={`Goal: under ${formatSeconds(targets.watch.p90_ms)}`}
          note={`9 in 10 replies start within this${week.replies_missing ? `; ${formatCount(week.replies_missing)} replies not timed` : ""}`}
          week={week}
          measure="p90_verdict"
        />
      </div>
    </section>
  );
}

function Goal({ title, info, value, goal, note, week, measure }: {
  title: string;
  info: React.ReactNode;
  value: string;
  goal: string;
  note: string;
  week: Week;
  measure: "answer_verdict" | "p90_verdict";
}) {
  return (
    <div className="goal">
      <h3 className="goal-title">{title}{info}</h3>
      <p className="goal-value">{value} <span>{goal}</span></p>
      <p className="goal-note">{note}</p>
      <VerdictMark verdict={week[measure]} />
    </div>
  );
}

// MARK: - Charts

function WeekCharts({ data, refreshing }: { data: WeeksData; refreshing: boolean }) {
  const recent = useMemo(() => (data.weeks.length > CHART_WEEKS ? { ...data, weeks: data.weeks.slice(-CHART_WEEKS) } : data), [data]);
  const marks = useMemo(() => releaseMarks(recent), [recent]);
  const times = useCallback((theme: ChartTheme) => replyTimeOption(recent, theme), [recent]);
  const answers = useCallback((theme: ChartTheme) => answerRateOption(recent, theme), [recent]);
  const { targets } = data;
  return (
    <div className="two-up">
      <Panel
        title="Answers you, by week"
        info={<Info term="answered" targets={targets} />}
        note={<LimitKey>Goal, {targets.watch.answer_pct}% or more</LimitKey>}
        refreshing={refreshing}
      >
        <QualityChart marks={marks} build={answers} height={230} describe="Share of turns answered each week, with the goal. The same numbers are in the Weeks table." />
      </Panel>
      <Panel
        title="Starts quickly, by week"
        info={<Info term="speed" targets={targets} />}
        note={<LimitKey>Goal, under {formatSeconds(targets.watch.p90_ms)}</LimitKey>}
        refreshing={refreshing}
      >
        <QualityChart marks={marks} build={times} height={230} describe="Wait for a reply each week, with the goal. The same numbers are in the Weeks table." />
      </Panel>
      <p className="chart-key">
        <span><i className="key-dot" /> judged week</span>
        <span><i className="key-dot hollow" /> too few turns</span>
        <span><i className="key-flag" /> worse than the baseline</span>
        {marks.length ? <span><i className="key-release" /> release<Info term="release" targets={targets} /></span> : null}
      </p>
    </div>
  );
}

// MARK: - Weeks table

function WeeksTable({ data, detail }: { data: WeeksData; detail: boolean }) {
  const { targets } = data;
  return (
    <div className="table-scroll" tabIndex={0} role="region" aria-label="Weeks table">
      <Table>
        <Table.Header>
          <Table.Row>
            <Table.Head>Week</Table.Head>
            <Table.Head>Answered</Table.Head>
            <Table.Head>9 in 10 replies start within</Table.Head>
            <Table.Head className="num">Turns<Info term="turn" targets={targets} /></Table.Head>
            {detail ? (
              <>
                <Table.Head className="num">Calls</Table.Head>
                <Table.Head className="num">Typical wait<Info term="typical" targets={targets} /></Table.Head>
                <Table.Head className="num">Slowest<Info term="slowest" targets={targets} /></Table.Head>
                <Table.Head className="num">Stopped<Info term="stopped" targets={targets} /></Table.Head>
                <Table.Head className="num">Interrupted<Info term="interrupted" targets={targets} /></Table.Head>
              </>
            ) : null}
          </Table.Row>
        </Table.Header>
        <Table.Body>
          {[...data.weeks].reverse().map((week) => <WeekRow key={week.week} week={week} data={data} detail={detail} />)}
        </Table.Body>
      </Table>
    </div>
  );
}

function WeekRow({ week, data, detail }: { week: Week; data: WeeksData; detail: boolean }) {
  const { baseline } = data;
  const isBaseline = baseline.p90?.week === week.week || baseline.answer?.week === week.week;
  const time = detail ? formatMs : formatSeconds;
  return (
    <Table.Row>
      <Table.Cell>
        <span className="cell-line">{formatWeek(week.week, week.end)}{isBaseline ? <Badge variant="info">Baseline</Badge> : null}<ReleaseTag releases={weekReleases(data.releases, week.week)} zone={data.time_zone} /></span>
      </Table.Cell>
      <Table.Cell><span className="cell-line"><b>{formatRate(week.answer_rate)}</b><VerdictMark verdict={week.answer_verdict} labels={SHORT_LABELS} flagLabel="Worse" /></span></Table.Cell>
      <Table.Cell><span className="cell-line"><b>{time(week.p90_ms)}</b><VerdictMark verdict={week.p90_verdict} labels={SHORT_LABELS} flagLabel="Worse" /></span></Table.Cell>
      <Table.Cell className="num">{formatCount(week.turns.model_turns)}</Table.Cell>
      {detail ? (
        <>
          <Table.Cell className="num">{formatCount(week.sessions)}</Table.Cell>
          <Table.Cell className="num">{time(week.p50_ms)}</Table.Cell>
          <Table.Cell className="num">{time(week.max_ms)}</Table.Cell>
          <Table.Cell className="num">{formatCount(week.turns.false_cancels)}</Table.Cell>
          <Table.Cell className="num">{formatCount(week.turns.cut_off)}</Table.Cell>
        </>
      ) : null}
    </Table.Row>
  );
}

// MARK: - Calls table

function CallsTable({ data, releases, detail }: { data: CallsData; releases: Release[]; detail: boolean }) {
  const { targets } = data;
  const target = targets.watch.p90_ms;
  return (
    <div className="table-scroll" tabIndex={0} role="region" aria-label="Calls table">
      <Table>
        <Table.Header>
          <Table.Row>
            <Table.Head>Started</Table.Head>
            <Table.Head>Reply waits</Table.Head>
            <Table.Head>Answered</Table.Head>
            <Table.Head className="num">Length</Table.Head>
            {detail ? (
              <>
                <Table.Head className="num">Typical wait<Info term="typical" targets={targets} /></Table.Head>
                <Table.Head className="num">9 in 10 within<Info term="speed" targets={targets} /></Table.Head>
                <Table.Head className="num">Tool errors<Info term="toolErrors" targets={targets} /></Table.Head>
                <Table.Head>Commit<Info term="commit" targets={targets} /></Table.Head>
                <Table.Head>Route<Info term="route" targets={targets} /></Table.Head>
              </>
            ) : null}
          </Table.Row>
        </Table.Header>
        <Table.Body>
          {data.calls.map((call) => (
            <Table.Row key={call.session_id}>
              <Table.Cell>
                <span className="cell-line">
                  <Link to={`/calls/${encodeURIComponent(call.session_id)}`} className="row-link">{formatDateTime(call.started, data.time_zone)}</Link>
                  <ReleaseTag releases={callReleases(releases, call.session_id)} zone={data.time_zone} />
                </span>
              </Table.Cell>
              <Table.Cell><ReplyBars replies={call.replies_ms} count={call.reply_count} targetMs={target} /></Table.Cell>
              <Table.Cell>{call.turns.model_turns ? `${call.turns.answered} of ${call.turns.model_turns}` : "–"}</Table.Cell>
              <Table.Cell className="num">{formatDuration(call.duration_s)}</Table.Cell>
              {detail ? (
                <>
                  <Table.Cell className="num">{formatMs(call.p50_ms)}</Table.Cell>
                  <Table.Cell className="num">{formatMs(call.p90_ms)}</Table.Cell>
                  <Table.Cell className="num">{formatCount(call.turns.tool_errors)}</Table.Cell>
                  <Table.Cell><span className="mono">{filterLabel("server_sha", call.server_sha)}</span></Table.Cell>
                  <Table.Cell>{routeName(call.route)}</Table.Cell>
                </>
              ) : null}
            </Table.Row>
          ))}
        </Table.Body>
      </Table>
    </div>
  );
}
