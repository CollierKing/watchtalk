import { Button } from "@cloudflare/kumo/components/button";
import { Checkbox } from "@cloudflare/kumo/components/checkbox";
import { Input, InputArea } from "@cloudflare/kumo/components/input";
import { Select } from "@cloudflare/kumo/components/select";
import { CheckCircleIcon } from "@phosphor-icons/react/dist/icons/CheckCircle";
import { PlusIcon } from "@phosphor-icons/react/dist/icons/Plus";
import { WarningIcon } from "@phosphor-icons/react/dist/icons/Warning";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, type CallCondition, type CheckInsData, type ScheduledCall } from "../lib/api.ts";
import {
  callError,
  callsError,
  checkTimeText,
  newCall,
  resultLine,
  summary,
  toggleWeekday,
  unknownPlaceholders,
  WEEKDAYS,
  weekdaysText,
  withCondition,
} from "../lib/check-ins.ts";
import { queryKeys } from "../lib/query-keys.ts";
import { ErrorState, LoadingState, Panel } from "./State.tsx";

// MARK: - Scheduled calls

export const CHECK_INS = "check-in-calls";
const TITLE = "Scheduled calls";

/** A call as the page edits it: `key` stays the same while it is typed, saved and given its id. */
interface Draft {
  key: string;
  call: ScheduledCall;
}

let nextKey = 0;
const drafts = (calls: ScheduledCall[]): Draft[] => calls.map((call) => ({ key: call.id ?? `new-${nextKey++}`, call }));

/**
 * Outside the settings form: the calls save on their own, and the results
 * change as the server rings, so this panel reads and saves them itself.
 */
export function CheckInsPanel() {
  const query = useQuery({ queryKey: queryKeys.checkIns.all, queryFn: api.checkIns, refetchInterval: 30_000 });
  return (
    <div className="settings">
      {query.error && !query.data ? (
        <Panel id={CHECK_INS} title={TITLE}><ErrorState error={query.error} onRetry={() => void query.refetch()} /></Panel>
      ) : !query.data ? (
        <Panel id={CHECK_INS} title={TITLE}><LoadingState label="Loading scheduled calls" /></Panel>
      ) : (
        <CallsView data={query.data} />
      )}
    </div>
  );
}

function CallsView({ data }: { data: CheckInsData }) {
  const client = useQueryClient();
  // Typed calls stay as typed while the results refresh underneath.
  const [list, setList] = useState<Draft[]>(() => drafts(data.calls));
  const [open, setOpen] = useState<string | null>(null);
  const show = (saved: CheckInsData) => client.setQueryData(queryKeys.checkIns.all, saved);
  const save = useMutation({
    mutationFn: api.saveCheckIns,
    onSuccess: (saved, sent) => {
      show(saved);
      // The saved calls come back in the same order, new ones with their ids.
      setList((current) => current.map((draft, i) => ({ key: draft.key, call: saved.calls[i] ?? draft.call })).slice(0, sent.length));
    },
  });
  const ring = useMutation({ mutationFn: api.ringCheckIn, onSuccess: show });
  const calls = list.map((d) => d.call);
  const error = callsError(calls, data);
  const unsaved = JSON.stringify(calls) !== JSON.stringify(data.calls);
  const change = (key: string, call: ScheduledCall) => {
    setList((current) => current.map((d) => (d.key === key ? { key, call } : d)));
    save.reset();
  };
  const remove = (key: string) => {
    setList((current) => current.filter((d) => d.key !== key));
    save.reset();
  };
  const add = () => {
    const [draft] = drafts([newCall()]);
    setList((current) => [...current, draft!]);
    setOpen(draft!.key);
    save.reset();
  };
  const on = calls.filter((c) => c.enabled).length;
  const needsHealthSync = calls.some((c) => c.enabled && (c.condition === "meal_not_logged" || c.condition === "no_workout"));
  const needsChores = calls.some((c) => c.enabled && c.condition === "chore_due");

  return (
    <Panel id={CHECK_INS} title={TITLE} note={`${on} of ${calls.length} on`}>
      <p className="form-help">
        WatchTalk rings your Watch at the times you set, when the call's condition holds. It opens with the prompt, and
        leaves the voicemail if you miss it. On the call, or when you call back, it logs what you say. Times are in{" "}
        {data.time_zone}. Save scheduled calls saves this panel; Save settings does not include it.
      </p>
      {needsHealthSync && !data.healthsync ? (
        <p className="form-help check-in-warning"><WarningIcon size={14} aria-hidden /> HealthSync is not set up above, so meal and workout calls cannot check yet.</p>
      ) : null}
      {needsChores && !data.chores ? (
        <p className="form-help check-in-warning"><WarningIcon size={14} aria-hidden /> The chore sheet is not set up above, so chore calls cannot check yet.</p>
      ) : null}

      {list.map(({ key, call }) => {
        const saved = call.id !== null && JSON.stringify(data.calls.find((c) => c.id === call.id)) === JSON.stringify(call);
        return (
          <CallBlock
            key={key}
            call={call}
            data={data}
            open={open === key}
            saved={saved}
            ringing={ring.isPending && ring.variables === call.id}
            onToggle={() => setOpen(open === key ? null : key)}
            onChange={(next) => change(key, next)}
            onRemove={() => remove(key)}
            onRing={() => call.id && ring.mutate(call.id)}
          />
        );
      })}
      {list.length ? null : <p className="form-help">No scheduled calls. Add one to have WatchTalk ring you.</p>}

      <div className="record-bar">
        <Button type="button" variant="secondary" disabled={list.length >= data.max_calls} onClick={add}>
          <PlusIcon size={16} aria-hidden /> New call
        </Button>
        <div className="call-save">
          <span className="save-result" role="status">
            {error ? <span className="save-error"><WarningIcon size={16} aria-hidden /> {error}</span> : null}
            {!error && unsaved && !save.isPending ? <span className="record-state">Unsaved changes</span> : null}
            {save.isError ? <span className="save-error"><WarningIcon size={16} aria-hidden /> Not saved: {save.error.message}</span> : null}
            {save.isSuccess && !unsaved ? <span className="save-done"><CheckCircleIcon size={16} weight="fill" aria-hidden /> Scheduled calls saved.</span> : null}
          </span>
          <Button type="button" variant="primary" disabled={error !== null || !unsaved} loading={save.isPending} onClick={() => save.mutate(calls)}>
            Save scheduled calls
          </Button>
        </div>
      </div>
      {ring.isError ? <span className="save-error" role="status"><WarningIcon size={16} aria-hidden /> {ring.error.message}</span> : null}
    </Panel>
  );
}

// MARK: - One call

function CallBlock({ call, data, open, saved, ringing, onToggle, onChange, onRemove, onRing }: {
  call: ScheduledCall;
  data: CheckInsData;
  open: boolean;
  saved: boolean;
  ringing: boolean;
  onToggle: () => void;
  onChange: (call: ScheduledCall) => void;
  onRemove: () => void;
  onRing: () => void;
}) {
  const set = (part: Partial<ScheduledCall>) => onChange({ ...call, ...part });
  const status = call.id ? data.status[call.id] : undefined;
  const problem = callError(call, data);
  const placeholders = data.conditions.find((c) => c.id === call.condition)?.placeholders ?? [];
  const formId = `call-${call.id ?? "new"}-form`;

  return (
    <section className="check-in" aria-label={call.name || "New call"}>
      <div className="call-head">
        <Checkbox label={call.name || "New call"} checked={call.enabled} onCheckedChange={(enabled) => set({ enabled })} />
        <Button type="button" variant="ghost" size="sm" aria-expanded={open} aria-controls={formId} onClick={onToggle}>
          {open ? "Done" : "Edit"}
        </Button>
      </div>
      <p className="call-summary">
        {summary(call)}
        {problem && !open ? <span className="save-error"> <WarningIcon size={14} aria-hidden /> Needs a fix</span> : null}
      </p>

      {open ? (
        <div id={formId} className="call-form">
          <div className="check-in-windows">
            <Input label="Name" description="Only on this page." value={call.name} maxLength={data.max_name_length} onChange={(e) => set({ name: e.target.value })} />
            <Input
              label="Caller title"
              description="Under “WatchTalk” on the ring screen."
              value={call.caller}
              maxLength={data.max_name_length}
              onChange={(e) => set({ caller: e.target.value })}
            />
          </div>
          <Days days={call.weekdays} onChange={(weekdays) => set({ weekdays })} />
          <div className="check-in-windows">
            <div className="call-field">
              <Select
                label="Rings"
                description="WatchTalk checks this in your data at each time."
                items={data.conditions.map((c) => ({ label: conditionLabel(c.id, c.label), value: c.id }))}
                value={call.condition}
                onValueChange={(next) => next && onChange(withCondition(call, next as CallCondition))}
              />
            </div>
            {call.condition === "no_workout" ? (
              <Input
                label="Days without a workout"
                type="number"
                inputMode="numeric"
                min={data.workout_days_range[0]}
                max={data.workout_days_range[1]}
                value={String(call.days)}
                onChange={(e) => set({ days: Number(e.target.value) })}
              />
            ) : null}
            {call.condition === "chore_due" ? (
              <Input
                label="Chore"
                description="As named on the chore list; empty for whichever chore is most overdue."
                value={call.chore}
                maxLength={100}
                onChange={(e) => set({ chore: e.target.value })}
              />
            ) : null}
          </div>
          {call.condition === "meal_not_logged" ? (
            <Windows call={call} meals={data.meals} onChange={(windows) => set({ windows })} />
          ) : (
            <Times times={call.times} max={data.max_times} onChange={(times) => set({ times })} />
          )}
          <Text label="Prompt" description="Why WatchTalk is calling. It opens the call with this." value={call.prompt} max={data.max_text_length} placeholders={placeholders} onChange={(prompt) => set({ prompt })} />
          <Text label="Voicemail" description="Spoken as written when you miss the ring." value={call.voicemail} max={data.max_text_length} placeholders={placeholders} onChange={(voicemail) => set({ voicemail })} />
          <div className="record-bar">
            <Button type="button" variant="secondary-destructive" onClick={onRemove}>Delete call</Button>
            <span className="form-help">Deleting takes effect when you save.</span>
          </div>
        </div>
      ) : null}

      <div className="record-bar">
        <span className="record-state">
          {status?.last ? `Last: ${resultLine(status.last, data.results)}` : "Not run yet"}
          {saved ? (status?.next ? ` · Next check ${checkTimeText(status.next)}` : " · Off") : " · Save to schedule it"}
        </span>
        <Button type="button" variant="secondary" disabled={!saved} loading={ringing} onClick={onRing}>Ring now</Button>
      </div>
    </section>
  );
}

/** The condition as the menu says it. */
function conditionLabel(id: CallCondition, label: string): string {
  return id === "always" ? "Always, at its times" : `Only when: ${label.charAt(0).toLowerCase()}${label.slice(1)}`;
}

// MARK: - Parts

function Days({ days, onChange }: { days: number[]; onChange: (days: number[]) => void }) {
  return (
    <fieldset className="check-in-days">
      <legend className="form-help">{weekdaysText(days)}</legend>
      {WEEKDAYS.map((name, day) => (
        <Checkbox key={name} label={name} checked={days.includes(day)} onCheckedChange={(on) => onChange(toggleWeekday(days, day, on))} />
      ))}
    </fieldset>
  );
}

function Times({ times, max, onChange }: { times: string[]; max: number; onChange: (times: string[]) => void }) {
  return (
    <div className="check-in-meals">
      <span className="call-label">Times</span>
      {times.map((time, index) => (
        <div key={index} className="call-time">
          <Input aria-label={`Time ${index + 1}`} type="time" value={time} onChange={(e) => onChange(times.map((t, i) => (i === index ? e.target.value : t)))} />
          {times.length > 1 ? (
            <Button type="button" variant="ghost" size="sm" onClick={() => onChange(times.filter((_, i) => i !== index))}>Remove</Button>
          ) : null}
        </div>
      ))}
      {times.length < max ? (
        <div>
          <Button type="button" variant="ghost" size="sm" onClick={() => onChange([...times, "12:00"])}>
            <PlusIcon size={14} aria-hidden /> Add a time
          </Button>
        </div>
      ) : null}
    </div>
  );
}

function Windows({ call, meals, onChange }: { call: ScheduledCall; meals: string[]; onChange: (windows: ScheduledCall["windows"]) => void }) {
  const windows = call.windows;
  const unused = meals.filter((meal) => !windows.some((w) => w.meal === meal));
  return (
    <div className="check-in-meals">
      <span className="call-label">Meal windows</span>
      {windows.map((window, index) => (
        <div key={window.meal} className="check-in-window call-window">
          <span className="check-in-meal">{window.meal}</span>
          {(["start", "end"] as const).map((edge) => (
            <Input
              key={edge}
              aria-label={`${window.meal} ${edge}`}
              type="time"
              value={window[edge]}
              onChange={(e) => onChange(windows.map((w, i) => (i === index ? { ...w, [edge]: e.target.value } : w)))}
            />
          ))}
          {windows.length > 1 ? (
            <Button type="button" variant="ghost" size="sm" onClick={() => onChange(windows.filter((_, i) => i !== index))}>Remove</Button>
          ) : null}
        </div>
      ))}
      <p className="form-help">A meal of that kind, or anything eaten inside its window, counts. The check runs when the window ends.</p>
      {unused.length ? (
        <div>
          <Button type="button" variant="ghost" size="sm" onClick={() => onChange([...windows, { meal: unused[0]!, start: "15:00", end: "16:00" }])}>
            <PlusIcon size={14} aria-hidden /> Add {unused[0]}
          </Button>
        </div>
      ) : null}
    </div>
  );
}

function Text({ label, description, value, max, placeholders, onChange }: {
  label: string;
  description: string;
  value: string;
  max: number;
  placeholders: string[];
  onChange: (value: string) => void;
}) {
  const unknown = unknownPlaceholders(value, placeholders);
  const fills = placeholders.length ? ` ${placeholders.map((p) => `{${p}}`).join(", ")} ${placeholders.length > 1 ? "are" : "is"} filled in.` : "";
  return (
    <div className="call-field">
      <InputArea label={label} description={`${description}${fills}`} value={value} maxLength={max} autoResize minRows={2} onValueChange={onChange} />
      {unknown.length ? (
        <span className="form-help check-in-warning">
          <WarningIcon size={14} aria-hidden /> {unknown.map((p) => `{${p}}`).join(", ")} will be spoken as written: this call does not fill it in.
        </span>
      ) : null}
    </div>
  );
}
