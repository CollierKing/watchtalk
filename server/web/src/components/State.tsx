import { Button } from "@cloudflare/kumo/components/button";
import { Loader } from "@cloudflare/kumo/components/loader";
import { ArrowClockwiseIcon } from "@phosphor-icons/react/dist/icons/ArrowClockwise";
import { WarningIcon } from "@phosphor-icons/react/dist/icons/Warning";
import type { ReactNode } from "react";

// MARK: - Panel

export function Panel({ id, title, info, note, children, className = "", refreshing = false, flush = false }: {
  /** Makes the panel a target for the contents list, focusable from it. */
  id?: string;
  title: string;
  info?: ReactNode;
  note?: ReactNode;
  children: ReactNode;
  className?: string;
  refreshing?: boolean;
  /** No padding: the body is a table. */
  flush?: boolean;
}) {
  return (
    <section id={id} tabIndex={id ? -1 : undefined} className={`panel ${className}`} aria-label={title}>
      <header className="panel-head">
        <h2 className="panel-heading">{title}{info}</h2>
        {note ? <span className="panel-note">{note}</span> : null}
      </header>
      <div className={`panel-body ${refreshing ? "refreshing" : ""} ${flush ? "flush" : ""}`} aria-busy={refreshing || undefined}>
        {children}
      </div>
    </section>
  );
}

// MARK: - States

export function LoadingState({ label }: { label: string }) {
  return (
    <div className="state" role="status">
      <Loader size="base" />
      <p>{label}</p>
    </div>
  );
}

export function EmptyState({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="state">
      <p>
        <strong>{title}</strong>
        {children ? <><br />{children}</> : null}
      </p>
    </div>
  );
}

export function ErrorState({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  return (
    <div className="state state-error" role="alert">
      <WarningIcon size={32} aria-hidden />
      <p>{error instanceof Error ? error.message : "The request failed."}</p>
      {onRetry ? (
        <Button size="sm" variant="secondary" type="button" icon={ArrowClockwiseIcon} onClick={onRetry}>
          Try again
        </Button>
      ) : null}
    </div>
  );
}
