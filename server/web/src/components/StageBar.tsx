import { Table } from "@cloudflare/kumo/components/table";
import type { Stages } from "../lib/api.ts";
import { formatCount, formatMs } from "../lib/format.ts";
import { segments, stageName, stageRows, stageUnit } from "../lib/stages.ts";

// MARK: - Stage bar

/** One bar of a reply's typical wait, split by part, with the parts named under it. */
export function StageBar({ stages, legend = true }: { stages: Stages | undefined; legend?: boolean }) {
  const parts = segments(stages);
  if (!parts.length) return <span className="muted">Not split</span>;
  const total = parts.reduce((sum, part) => sum + part.ms, 0);
  const label = parts.map((part) => `${part.label} ${formatMs(part.ms)}`).join(", ");
  return (
    <span className="stage-wrap">
      <span className="stage-bar" role="img" aria-label={label} title={label}>
        {parts.map((part) => (
          <span key={part.key} className="stage-part" data-stage={part.key} style={{ flexGrow: part.ms / total }} />
        ))}
      </span>
      {legend ? (
        <span className="stage-legend">
          {parts.map((part) => (
            <span key={part.key}><i data-stage={part.key} />{part.label} {formatMs(part.ms)}</span>
          ))}
        </span>
      ) : null}
    </span>
  );
}

// MARK: - Stage table

export const formatStage = (name: string, value: number | undefined) => {
  if (value === undefined) return "–";
  const unit = stageUnit(name);
  return unit === "ms" ? formatMs(value) : unit === "rate" ? value.toFixed(1) : formatCount(value);
};

/** Each stage value's typical (p50) and 9 in 10 (p90) over the turns. */
export function StageTable({ stages }: { stages: Stages }) {
  return (
    <div className="table-scroll" tabIndex={0} role="region" aria-label="Stage times table">
      <Table>
        <Table.Header>
          <Table.Row>
            <Table.Head>Step</Table.Head>
            <Table.Head className="num">Typical</Table.Head>
            <Table.Head className="num">9 in 10 within</Table.Head>
          </Table.Row>
        </Table.Header>
        <Table.Body>
          {stageRows(stages).map(([name, value]) => (
            <Table.Row key={name}>
              <Table.Cell>{stageName(name)}</Table.Cell>
              <Table.Cell className="num">{formatStage(name, value.p50)}</Table.Cell>
              <Table.Cell className="num">{formatStage(name, value.p90)}</Table.Cell>
            </Table.Row>
          ))}
        </Table.Body>
      </Table>
    </div>
  );
}
