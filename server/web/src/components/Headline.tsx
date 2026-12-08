import { CheckCircleIcon } from "@phosphor-icons/react/dist/icons/CheckCircle";
import { HourglassMediumIcon } from "@phosphor-icons/react/dist/icons/HourglassMedium";
import { WarningCircleIcon } from "@phosphor-icons/react/dist/icons/WarningCircle";
import type { ReactNode } from "react";
import type { Headline } from "../lib/verdict.ts";

// MARK: - Headline

const ICONS = { good: CheckCircleIcon, bad: WarningCircleIcon, waiting: HourglassMediumIcon };

/** The page's answer in one line. */
export function HeadlineRow({ headline, when, children }: { headline: Headline; when: string; children?: ReactNode }) {
  const Icon = ICONS[headline.tone];
  return (
    <header className="headline" data-tone={headline.tone}>
      <Icon size={26} weight="fill" aria-hidden />
      <div>
        <h2 className="headline-text">{headline.text} {children}</h2>
        <span className="headline-when">{when}</span>
      </div>
    </header>
  );
}
