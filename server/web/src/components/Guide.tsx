import { Button } from "@cloudflare/kumo/components/button";
import { Dialog } from "@cloudflare/kumo/components/dialog";
import { QuestionIcon } from "@phosphor-icons/react/dist/icons/Question";
import { XIcon } from "@phosphor-icons/react/dist/icons/X";
import type { Targets } from "../lib/api.ts";
import { glossary, type Term } from "../lib/glossary.ts";

// MARK: - Guide

export interface Step {
  title: string;
  text: string;
}

/** A short page guide: what it is for, what good looks like, what to do, then the words it uses. */
export function Guide({ title, steps, terms, targets }: { title: string; steps: Step[]; terms: Term[]; targets: Targets }) {
  const words = glossary(targets);
  return (
    <Dialog.Root>
      <Dialog.Trigger render={(props) => <Button {...props} size="sm" variant="secondary" icon={QuestionIcon}>How to read this</Button>} />
      <Dialog className="guide" size="lg">
        <div className="guide-head">
          <Dialog.Title className="guide-title">{title}</Dialog.Title>
          <Dialog.Close render={(props) => <Button {...props} size="sm" variant="ghost" shape="square" icon={XIcon} aria-label="Close" />} />
        </div>
        <div className="guide-body">
          {steps.map((step) => (
            <section key={step.title}>
              <h3>{step.title}</h3>
              <p>{step.text}</p>
            </section>
          ))}
          <h3>Words on this page</h3>
          <dl>
            {terms.map((term) => (
              <div key={term}>
                <dt>{words[term].title}</dt>
                <dd>{words[term].text}</dd>
              </div>
            ))}
          </dl>
        </div>
      </Dialog>
    </Dialog.Root>
  );
}
