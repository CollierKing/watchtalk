import { Badge } from "@cloudflare/kumo/components/badge";
import { Collapsible } from "@cloudflare/kumo/components/collapsible";
import { Switch } from "@cloudflare/kumo/components/switch";
import { Table } from "@cloudflare/kumo/components/table";
import { useQuery } from "@tanstack/react-query";
import { useCallback, useMemo } from "react";
import { useSearchParams } from "react-router";
import { FilterSelect } from "../components/FilterSelect.tsx";
import { Guide, type Step } from "../components/Guide.tsx";
import { HeadlineRow } from "../components/Headline.tsx";
import { Info } from "../components/Info.tsx";
import { LimitKey, QualityChart } from "../components/QualityChart.tsx";
import { NewCommitTag } from "../components/ReleaseTag.tsx";
import { formatStage, StageBar } from "../components/StageBar.tsx";
import { EmptyState, ErrorState, LoadingState, Panel } from "../components/State.tsx";
import { VerdictMark } from "../components/VerdictMark.tsx";
import { api, type Batch, type BenchmarkData, type Fixture, type Targets } from "../lib/api.ts";
import { batchMarks, fixtureP90Option, nearbyVoicesOption, type ChartTheme } from "../lib/chart-options.ts";
import { commitTitle } from "../lib/commits.ts";
import { useDetail } from "../lib/detail.ts";
import { filterLabel, fixtureName, fixtureWhat, formatCount, formatDateTime, formatMs, formatRate, formatSeconds } from "../lib/format.ts";
import type { Term } from "../lib/glossary.ts";
import { queryKeys } from "../lib/query-keys.ts";
import { isNewCommit } from "../lib/releases.ts";
import { batchHeadline, SHORT_LABELS } from "../lib/verdict.ts";

// MARK: - Benchmark

const CHART_BATCHES = 30;

function guideSteps(targets: Targets): Step[] {
  return [
    { title: "What this page is for", text: "It tells you whether a change to the server or its model made WatchTalk worse. The same recorded speech is played to the server each time, so only the code or the model can change the result." },
    {
      title: "What success looks like",
      text: `Every question is answered (${targets.benchmark.answer_pct}%), and 9 in 10 replies start in under ${formatSeconds(targets.benchmark.p90_ms)}, in three tests: quiet question, tool question and barge-in. Nearby voices has no goal yet.`,
    },
    { title: "How to use it", text: "Run watchtalk-benchmark after a server or model change. Read the top line: if a test failed, compare its commit with the batch before." },
  ];
}

const GUIDE_TERMS: Term[] = ["benchmark", "benchmarkAnswered", "benchmarkSpeed", "nearbyVoices", "commit", "stopped", "interrupted"];

export function BenchmarkPage() {
  const query = useQuery({ queryKey: queryKeys.benchmark.all, queryFn: api.benchmark });
  const [params, setParams] = useSearchParams();
  const commit = params.get("commit") ?? "";
  const commits = useMemo(() => [...new Set(query.data?.batches.flatMap((batch) => batch.server_sha) ?? [])], [query.data]);
  const batches = query.data?.batches.filter((batch) => !commit || batch.server_sha.includes(commit)) ?? [];
  const setCommit = (value: string) =>
    setParams((current) => {
      const next = new URLSearchParams(current);
      if (value) next.set("commit", value);
      else next.delete("commit");
      return next;
    }, { replace: true });

  return (
    <div className="page">
      <div className="page-bar">
        <div>
          <h1 className="page-title">Benchmark</h1>
          <span className="page-context">Did a change make WatchTalk worse?</span>
        </div>
        {query.data ? (
          <div className="page-tools">
            <FilterSelect
              label="Server commit"
              info={<Info term="commit" targets={query.data.targets} />}
              value={commit}
              options={commits}
              optionLabel={(option) => filterLabel("server_sha", option)}
              onChange={setCommit}
            />
            <Guide title="How to read Benchmark" steps={guideSteps(query.data.targets)} terms={GUIDE_TERMS} targets={query.data.targets} />
          </div>
        ) : null}
      </div>
      {query.error ? (
        <div className="panel tall"><ErrorState error={query.error} onRetry={() => void query.refetch()} /></div>
      ) : !query.data ? (
        <div className="panel tall"><LoadingState label="Loading the benchmark" /></div>
      ) : batches.length === 0 ? (
        <div className="panel tall">
          {commit ? (
            <EmptyState title="No batches from this commit">Choose another commit.</EmptyState>
          ) : (
            <EmptyState title="No benchmark batches yet">Run watchtalk-benchmark against a server with MLflow.</EmptyState>
          )}
        </div>
      ) : (
        <BatchViews data={query.data} batches={batches} refreshing={query.isFetching} />
      )}
    </div>
  );
}

function BatchViews({ data, batches, refreshing }: { data: BenchmarkData; batches: Batch[]; refreshing: boolean }) {
  const { targets, time_zone: zone } = data;
  const [detail, setDetail] = useDetail();
  const oldestFirst = useMemo(() => batches.slice(0, CHART_BATCHES).reverse(), [batches]);
  const p90 = useCallback((theme: ChartTheme) => fixtureP90Option(oldestFirst, targets, zone, theme), [oldestFirst, targets, zone]);
  const voices = useCallback((theme: ChartTheme) => nearbyVoicesOption(oldestFirst, targets, zone, theme), [oldestFirst, targets, zone]);
  const marks = useMemo(() => batchMarks(oldestFirst, zone), [oldestFirst, zone]);
  const inOrder = useMemo(() => [...data.batches].reverse(), [data.batches]);
  // Compared with the batch before it, also when a filter hides that one.
  const changed = (batch: Batch) => isNewCommit(inOrder, inOrder.indexOf(batch));
  const [latest, ...earlier] = batches as [Batch, ...Batch[]];
  return (
    <>
      <section className="panel" aria-label="Latest batch">
        <HeadlineRow headline={batchHeadline(latest, targets)} when={`Latest batch, ${formatDateTime(latest.started, zone)}. ${batchCommits(latest)}`}>
          <Info term="benchmark" targets={targets} />
          {latest.batch === targets.benchmark.baseline_batch ? <Badge variant="info">Baseline</Badge> : null}
          {changed(latest) ? <NewCommitTag /> : null}
        </HeadlineRow>
        <FixtureTable fixtures={latest.fixtures} targets={targets} detail={detail} />
        <StageRows fixtures={latest.fixtures} targets={targets} />
      </section>
      <div className="section-bar">
        <Switch size="sm" label="More detail" checked={detail} onCheckedChange={setDetail} />
      </div>
      <div className="two-up">
        <Panel
          title="Starts within, by batch"
          info={<Info term="benchmarkSpeed" targets={targets} />}
          note={<LimitKey>Goal, under {formatSeconds(targets.benchmark.p90_ms)}</LimitKey>}
          refreshing={refreshing}
        >
          <QualityChart marks={marks} build={p90} height={230} describe="How soon 9 in 10 replies start in each test, for each batch, with the goal. The same numbers are in the batch tables." />
        </Panel>
        <Panel
          title="Answered with nearby voices"
          info={<Info term="nearbyVoices" targets={targets} />}
          note={<LimitKey>Flagged below {targets.benchmark.nearby_voices_flag_pct}%</LimitKey>}
          refreshing={refreshing}
        >
          <QualityChart marks={marks} build={voices} height={230} describe="Share of turns answered with nearby voices, for each batch. The same numbers are in the batch tables." />
        </Panel>
      </div>
      {inOrder.some(changed) ? <p className="chart-key"><span><i className="key-release" /> new commit</span></p> : null}
      {earlier.length ? <h2 className="section-title">Earlier batches</h2> : null}
      {earlier.map((batch) => {
        const headline = batchHeadline(batch, targets);
        return (
          <section className="panel details" key={batch.batch}>
            <Collapsible.Root>
              <div className="details-head">
                <Collapsible.DefaultTrigger>
                  <span className="batch-name">{formatDateTime(batch.started, zone)}<small>{batchCommits(batch)}</small></span>
                </Collapsible.DefaultTrigger>
                <span className="details-end">
                  {changed(batch) ? <NewCommitTag /> : null}
                  {batch.batch === targets.benchmark.baseline_batch ? <Badge variant="info">Baseline</Badge> : null}
                  <Badge variant={headline.tone === "good" ? "success" : headline.tone === "bad" ? "error" : "outline"}>{headline.text}</Badge>
                </span>
              </div>
              <Collapsible.Panel>
                <FixtureTable fixtures={batch.fixtures} targets={targets} detail={detail} />
                <StageRows fixtures={batch.fixtures} targets={targets} />
              </Collapsible.Panel>
            </Collapsible.Root>
          </section>
        );
      })}
    </>
  );
}

const batchCommits = (batch: Batch) =>
  `Commit ${batch.server_sha.map((sha) => [filterLabel("server_sha", sha), commitTitle(sha)].filter(Boolean).join(", ")).join("; ")}. ` +
  `Model ${batch.model.map((model) => filterLabel("model", model)).join(", ")}.`;

// MARK: - Stages

/** Where each test's time went: the typical split of its waits, the model's first token and its speed. */
function StageRows({ fixtures, targets }: { fixtures: Fixture[]; targets: Targets }) {
  const timed = [...fixtures].sort(byTarget(targets)).filter((entry) => Object.keys(entry.stages).length);
  if (!timed.length) return null;
  return (
    <div className="stage-rows">
      <h3 className="stage-title">Where the time went<Info term="stages" targets={targets} /></h3>
      <div className="table-scroll" tabIndex={0} role="region" aria-label="Where the time went, by test">
        <Table>
          <Table.Header>
            <Table.Row>
              <Table.Head>Test</Table.Head>
              <Table.Head>Typical wait, by step</Table.Head>
              <Table.Head className="num">First token</Table.Head>
              <Table.Head className="num">Tokens/s</Table.Head>
            </Table.Row>
          </Table.Header>
          <Table.Body>
            {timed.map((entry) => (
              <Table.Row key={entry.fixture}>
                <Table.Cell>{fixtureName(entry.fixture)}</Table.Cell>
                <Table.Cell><StageBar stages={entry.stages} /></Table.Cell>
                <Table.Cell className="num">{formatStage("llm_ttft_ms", entry.stages["llm_ttft_ms"]?.p50)}</Table.Cell>
                <Table.Cell className="num">{formatStage("tokens_per_s", entry.stages["tokens_per_s"]?.p50)}</Table.Cell>
              </Table.Row>
            ))}
          </Table.Body>
        </Table>
      </div>
    </div>
  );
}

// MARK: - Fixtures

/** Tests with a goal first, nearby voices last. */
const byTarget = (targets: Targets) => (a: Fixture, b: Fixture) =>
  Number(targets.benchmark.fixtures.includes(b.fixture)) - Number(targets.benchmark.fixtures.includes(a.fixture)) ||
  a.fixture.localeCompare(b.fixture);

function FixtureTable({ fixtures, targets, detail }: { fixtures: Fixture[]; targets: Targets; detail: boolean }) {
  const { benchmark } = targets;
  const time = detail ? formatMs : formatSeconds;
  return (
    <div className="table-scroll" tabIndex={0} role="region" aria-label="Tests table">
      <Table>
        <Table.Header>
          <Table.Row>
            <Table.Head>Test</Table.Head>
            <Table.Head>Answered<Info term="benchmarkAnswered" targets={targets} /></Table.Head>
            <Table.Head>Starts within<Info term="benchmarkSpeed" targets={targets} /></Table.Head>
            {detail ? (
              <>
                <Table.Head className="num">Sessions</Table.Head>
                <Table.Head className="num">Turns<Info term="turn" targets={targets} /></Table.Head>
                <Table.Head className="num">Typical wait<Info term="typical" targets={targets} /></Table.Head>
              </>
            ) : null}
            <Table.Head className="num">Stopped<Info term="stopped" targets={targets} /></Table.Head>
            <Table.Head className="num">Interrupted<Info term="interrupted" targets={targets} /></Table.Head>
          </Table.Row>
        </Table.Header>
        <Table.Body>
          {[...fixtures].sort(byTarget(targets)).map((entry) => {
            const voices = entry.fixture === benchmark.nearby_voices_fixture;
            return (
              <Table.Row key={entry.fixture}>
                <Table.Cell>
                  <span className="test-name">{fixtureName(entry.fixture)}<small>{fixtureWhat(entry.fixture)}</small></span>
                </Table.Cell>
                <Table.Cell>
                  <span className="cell-line">
                    <b>{formatRate(entry.answer_rate)}</b>
                    <VerdictMark verdict={entry.answer_verdict} labels={SHORT_LABELS} flagLabel={voices ? `Below ${benchmark.nearby_voices_flag_pct}%` : "Flagged"} />
                  </span>
                  {entry.sessions_without_turns ? <small className="muted">{formatCount(entry.sessions_without_turns)} sessions without a turn</small> : null}
                </Table.Cell>
                <Table.Cell>
                  <span className="cell-line">
                    <b>{entry.replies_missing ? "Not timed" : time(entry.p90_ms)}</b>
                    {voices ? <Badge variant="outline">No goal</Badge> : <VerdictMark verdict={entry.p90_verdict} labels={SHORT_LABELS} flagLabel="Slower" />}
                  </span>
                </Table.Cell>
                {detail ? (
                  <>
                    <Table.Cell className="num">{formatCount(entry.sessions)}</Table.Cell>
                    <Table.Cell className="num">{formatCount(entry.turns.model_turns)}</Table.Cell>
                    <Table.Cell className="num">{time(entry.p50_ms)}</Table.Cell>
                  </>
                ) : null}
                <Table.Cell className="num">{formatCount(entry.turns.false_cancels)}</Table.Cell>
                <Table.Cell className="num">{formatCount(entry.turns.cut_off)}</Table.Cell>
              </Table.Row>
            );
          })}
        </Table.Body>
      </Table>
    </div>
  );
}
