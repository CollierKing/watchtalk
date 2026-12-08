import { ArrowSquareOutIcon } from "@phosphor-icons/react/dist/icons/ArrowSquareOut";
import { CaretRightIcon } from "@phosphor-icons/react/dist/icons/CaretRight";
import { useEffect, useRef, useState } from "react";
import type { ChatStep, ChatTurn } from "../lib/chat-api.ts";
import { argsText, modelFacts, stepFailed, stepName, stepOutcome, stepShares, turnFacts, turnNote } from "../lib/chat.ts";
import { formatSeconds } from "../lib/format.ts";

// MARK: - Turn bar

/** The turn's steps as one bar, each as wide as its share of the time: model calls dark, tools mint, failures orange. */
export function TurnBar({ steps }: { steps: ChatStep[] }) {
  const shares = stepShares(steps);
  if (!steps.length) return null;
  return (
    <span className="turn-bar" aria-hidden>
      {shares.map(({ step, share }) => (
        <i
          key={step.seq}
          data-kind={step.kind}
          data-failed={stepFailed(step) || undefined}
          data-running={step.outcome === null || undefined}
          style={{ flexGrow: share > 0 ? share : 0, flexBasis: share > 0 ? 0 : "6px" }}
        />
      ))}
    </span>
  );
}

// MARK: - Steps

function StepRow({ step }: { step: ChatStep }) {
  const facts = step.kind === "model" ? modelFacts(step.stats) : [];
  const head = (
    <>
      <span className="turn-step-dot" data-kind={step.kind} data-failed={stepFailed(step) || undefined} aria-hidden />
      <span className="turn-step-name">{stepName(step)}</span>
      <span className="turn-step-outcome" data-failed={stepFailed(step) || undefined}>{stepOutcome(step)}</span>
      <span className="turn-step-ms">{step.ms === null ? "" : formatSeconds(step.ms)}</span>
    </>
  );
  if (step.kind === "model") {
    return (
      <li className="turn-step">
        <div className="turn-step-head">
          <span aria-hidden />
          {head}
        </div>
        {facts.length ? (
          <dl className="turn-step-facts">
            {facts.map((fact) => (
              <div key={fact.label}>
                <dt>{fact.label}</dt>
                <dd>{fact.value}</dd>
              </div>
            ))}
          </dl>
        ) : null}
      </li>
    );
  }
  return (
    <li className="turn-step">
      <details className="turn-tool">
        <summary className="turn-step-head">
          <CaretRightIcon size={11} weight="bold" className="turn-tool-caret" aria-hidden />
          {head}
        </summary>
        <div className="turn-tool-body">
          <h4>Arguments</h4>
          <pre>{argsText(step.args) || "None"}</pre>
          <h4>Result</h4>
          <pre>{step.result ?? (step.outcome === null ? "Running…" : "None")}</pre>
        </div>
      </details>
    </li>
  );
}

// MARK: - Turn details

/** Under a reply: the bar, the numbers, and on request each step with its arguments and result. */
export function TurnDetails({ turn, live = false }: { turn: ChatTurn; live?: boolean }) {
  const [open, setOpen] = useState(live);
  const list = useRef<HTMLOListElement>(null);
  const opened = useRef(false);
  // Steps opened by the reader come into view; a live turn's own steps are followed by the thread.
  useEffect(() => {
    if (open && opened.current) list.current?.scrollIntoView({ block: "nearest" });
  }, [open]);
  const facts = live ? [] : turnFacts(turn);
  const note = live ? null : turnNote(turn);
  const running = turn.steps.find((step) => step.outcome === null);
  return (
    <div className="turn">
      <div className="turn-line">
        <TurnBar steps={turn.steps} />
        {live ? <span className="turn-live">{running ? `${stepName(running)} working…` : "Writing…"}</span> : null}
        {note ? <span className="turn-note">{note}</span> : null}
        {facts.length ? (
          <dl className="turn-facts">
            {facts.map((fact) => (
              <div key={fact.label}>
                <dt>{fact.label}</dt>
                <dd>{fact.value}</dd>
              </div>
            ))}
          </dl>
        ) : null}
        {turn.steps.length ? (
          <button type="button" className="turn-toggle" aria-expanded={open} onClick={() => {
              opened.current = true;
              setOpen(!open);
            }}>
            {open ? "Hide steps" : "Steps"}
          </button>
        ) : null}
        {turn.trace ? (
          <a className="turn-trace" href={turn.trace} target="_blank" rel="noreferrer">
            Trace <ArrowSquareOutIcon size={12} aria-hidden />
          </a>
        ) : null}
      </div>
      {open ? (
        <ol ref={list} className="turn-steps" aria-label="Steps">
          {turn.steps.map((step) => (
            <StepRow key={step.seq} step={step} />
          ))}
        </ol>
      ) : null}
    </div>
  );
}
