import { Popover } from "@cloudflare/kumo/components/popover";
import { InfoIcon } from "@phosphor-icons/react/dist/icons/Info";
import type { Targets } from "../lib/api.ts";
import { glossary, type Term } from "../lib/glossary.ts";

// MARK: - Info button

/** Explains a term in plain words: on hover with a mouse, on a tap with a finger, on Enter with a keyboard. */
export function Info({ term, targets }: { term: Term; targets: Targets }) {
  const entry = glossary(targets)[term];
  return (
    <Popover>
      <Popover.Trigger
        openOnHover
        delay={150}
        render={
          <button type="button" className="info-button" aria-label={`What is this? ${entry.title}`}>
            <InfoIcon size={15} aria-hidden />
          </button>
        }
      />
      <Popover.Content className="info-pop">
        <Popover.Title>{entry.title}</Popover.Title>
        <Popover.Description>{entry.text}</Popover.Description>
      </Popover.Content>
    </Popover>
  );
}
