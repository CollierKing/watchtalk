import { Button } from "@cloudflare/kumo/components/button";
import { Checkbox } from "@cloudflare/kumo/components/checkbox";
import { Combobox } from "@cloudflare/kumo/components/combobox";
import { Input } from "@cloudflare/kumo/components/input";
import { Select } from "@cloudflare/kumo/components/select";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircleIcon } from "@phosphor-icons/react/dist/icons/CheckCircle";
import { WarningIcon } from "@phosphor-icons/react/dist/icons/Warning";
import { useState, type FormEvent } from "react";
import { CheckInsPanel } from "../components/CheckInsPanel.tsx";
import { Contents } from "../components/Contents.tsx";
import { ErrorState, LoadingState, Panel } from "../components/State.tsx";
import { api, type RecordingsData, type SettingsData, type TimingField } from "../lib/api.ts";
import { words } from "../lib/format.ts";
import { queryKeys } from "../lib/query-keys.ts";
import {
  callsLeft,
  callsToRecord,
  eluvixTierItems,
  formFromSettings,
  secondsText,
  settingsPayload,
  storedLine,
  TIMING_FIELDS,
  timingError,
  watchCalls,
  WEATHER_DAYS,
  WEATHER_UNITS,
} from "../lib/settings-form.ts";

// MARK: - Settings

const SERVER_ZONE = "The server's own";
// The "Save settings" button sits below the recordings panel, outside the form, and submits it by id.
const FORM_ID = "settings-form";
// The panels in page order, for the contents list.
const SECTIONS = [
  { id: "acknowledgment", title: "Acknowledgment" },
  { id: "timing", title: "Timing" },
  { id: "todo-file", title: "Todo file" },
  { id: "healthsync", title: "HealthSync" },
  { id: "time-zone", title: "Time zone" },
  { id: "weather", title: "Weather" },
  { id: "chores", title: "Chores" },
  { id: "eluvix", title: "Eluvix" },
  { id: "tools", title: "Tools" },
  { id: "check-in-calls", title: "Scheduled calls" },
  { id: "voice-recordings", title: "Voice recordings" },
] as const;
const RECORDINGS = "voice-recordings";
// The call timing fields, in the words of the page.
const TIMING: Record<TimingField, { label: string; help: string }> = {
  turn_wait_ms: {
    label: "End-of-turn wait (seconds)",
    help: "When WatchTalk thinks you have not finished your sentence, how long it waits for you to go on. Shorter answers sooner, but a longer pause ends your turn.",
  },
  cue_after_ms: {
    label: "Slow-turn line (seconds)",
    help: 'WatchTalk says "On it." or "Checking." as soon as a tool starts, and "One sec." when neither an answer nor a tool has started this long after you stop. 0 turns both off.',
  },
  unheard_timeout_ms: {
    label: "No-transcript timeout (seconds)",
    help: "How long WatchTalk waits for speech it could not make out before it says \"Sorry, I didn't catch that.\" At least the end-of-turn wait.",
  },
};

export function SettingsPage() {
  // Read fresh on every visit and then left alone, so a refetch never overwrites what is being typed.
  const query = useQuery({ queryKey: queryKeys.settings.all, queryFn: api.settings, staleTime: Infinity, gcTime: 0, refetchOnWindowFocus: false });
  return (
    <div className="page settings-page">
      <div className="page-bar">
        <div>
          <h1 className="page-title">Settings</h1>
          <span className="page-context">Changes apply from the next call.</span>
        </div>
      </div>
      {query.error && !query.data ? (
        <div className="settings-column"><div className="panel tall"><ErrorState error={query.error} onRetry={() => void query.refetch()} /></div></div>
      ) : !query.data ? (
        <div className="settings-column"><div className="panel tall"><LoadingState label="Loading settings" /></div></div>
      ) : (
        <SettingsView data={query.data} />
      )}
    </div>
  );
}

// MARK: - Voice recordings

/** Outside the settings form: a call counts the calls left down, so this panel reads and saves them on its own. */
function RecordingsPanel() {
  const query = useQuery({ queryKey: queryKeys.recordings.all, queryFn: api.recordings, refetchInterval: 10_000 });
  return (
    <div className="settings">
      {query.error && !query.data ? (
        <Panel id={RECORDINGS} title="Voice recordings"><ErrorState error={query.error} onRetry={() => void query.refetch()} /></Panel>
      ) : !query.data ? (
        <Panel id={RECORDINGS} title="Voice recordings"><LoadingState label="Loading recordings" /></Panel>
      ) : (
        <RecordingsView data={query.data} />
      )}
    </div>
  );
}

function RecordingsView({ data }: { data: RecordingsData }) {
  const client = useQueryClient();
  const [typed, setTyped] = useState("5");
  const show = (saved: RecordingsData) => client.setQueryData(queryKeys.recordings.all, saved);
  const setCalls = useMutation({ mutationFn: api.setRecordCalls, onSuccess: show });
  const remove = useMutation({ mutationFn: api.deleteRecordings, onSuccess: show });
  const calls = callsToRecord(typed, data.max_record_calls);
  const failed = setCalls.error ?? remove.error;
  const confirmDelete = () => {
    if (window.confirm(`Delete every recording (${storedLine(data)})? This cannot be undone.`)) remove.mutate();
  };

  return (
    <Panel id={RECORDINGS} title="Voice recordings" note={callsLeft(data.record_calls)}>
      <p className="form-help">
        Saves each stretch of speech in your next Watch calls as audio files on this Mac, to test telling your voice
        apart from other people's. Everyone near the Watch is recorded, so let them know. Test client and benchmark
        calls are never recorded. Start, Stop and Delete all take effect at once; Save settings does not include them.
      </p>
      {data.record_calls === 0 ? (
        <div className="record-bar">
          <Input
            label="Watch calls to record"
            type="number"
            inputMode="numeric"
            min={1}
            max={data.max_record_calls}
            value={typed}
            onChange={(event) => setTyped(event.target.value)}
            error={typed && calls === null ? `A whole number from 1 to ${data.max_record_calls}.` : undefined}
          />
          <Button type="button" variant="primary" disabled={calls === null} loading={setCalls.isPending} onClick={() => calls && setCalls.mutate(calls)}>
            Start recording
          </Button>
        </div>
      ) : (
        <div className="record-bar">
          <span className="record-state">Recording your next {watchCalls(data.record_calls)}.</span>
          <Button type="button" variant="secondary" loading={setCalls.isPending} onClick={() => setCalls.mutate(0)}>Stop</Button>
        </div>
      )}
      {data.recording_now ? <p className="form-help">A call is being recorded now.</p> : null}
      <div className="record-bar">
        <span className="record-state">
          {storedLine(data)}{data.calls ? <> in <code>{data.folder}</code></> : null}
        </span>
        <Button type="button" variant="destructive" disabled={data.calls === 0} loading={remove.isPending} onClick={confirmDelete}>
          Delete all
        </Button>
      </div>
      {failed ? <span className="save-error" role="status"><WarningIcon size={16} aria-hidden /> {failed.message}</span> : null}
    </Panel>
  );
}

function SettingsView({ data }: { data: SettingsData }) {
  const client = useQueryClient();
  const [form, setForm] = useState(() => formFromSettings(data));
  const set = (change: Partial<typeof form>) => {
    setForm((current) => ({ ...current, ...change }));
    save.reset();
  };
  const save = useMutation({
    mutationFn: api.saveSettings,
    onSuccess: (saved) => {
      client.setQueryData(queryKeys.settings.all, saved);
      setForm(formFromSettings(saved));
      // The time zone decides which week a call belongs to.
      void client.invalidateQueries({ queryKey: queryKeys.weeks.all });
      void client.invalidateQueries({ queryKey: queryKeys.calls.all });
      void client.invalidateQueries({ queryKey: queryKeys.benchmark.all });
    },
  });
  const timingErrors = Object.fromEntries(
    TIMING_FIELDS.map((field) => [field, timingError(field, form.timing[field], data.timing_ranges[field])]),
  ) as Record<TimingField, string | null>;
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!save.isPending && !Object.values(timingErrors).some(Boolean)) save.mutate(settingsPayload(form));
  };
  const setTiming = (field: TimingField, typed: string) => set({ timing: { ...form.timing, [field]: typed } });
  const timingFields = TIMING_FIELDS.filter((field) => data.timing_defaults[field] !== undefined);
  const setTool = (name: string, on: boolean) =>
    set({ tools: on ? [...form.tools, name] : form.tools.filter((tool) => tool !== name) });

  return (
    <div className="settings-layout">
      <Contents entries={SECTIONS} label="Settings sections" />
      <div className="settings-column">
        <form id={FORM_ID} className="settings" onSubmit={submit} autoComplete="off">
          <Panel id="acknowledgment" title="Acknowledgment" note={form.acknowledgment_on ? "On" : "Off"}>
            <p className="form-help">
              {data.acknowledgment_available
                ? "Spoken in the call's voice as soon as a call connects, so you know WatchTalk is listening. Speak over it to cut it short. A call WatchTalk places itself greets you instead."
                : "This profile cannot speak an acknowledgment. The setting is kept for a profile that can."}
            </p>
            <Checkbox
              label="Speak an acknowledgment when a call connects"
              checked={form.acknowledgment_on}
              onCheckedChange={(on) => set({ acknowledgment_on: on })}
            />
            <Input
              label="Phrase"
              description={`Leave empty for "${data.acknowledgment_default}".`}
              value={form.acknowledgment_phrase}
              onChange={(event) => set({ acknowledgment_phrase: event.target.value })}
              placeholder={data.acknowledgment_default}
              maxLength={data.acknowledgment_max_length}
              disabled={!form.acknowledgment_on}
            />
          </Panel>

          <Panel id="timing" title="Timing">
            <p className="form-help">
              {timingFields.length
                ? "How long WatchTalk waits at each point of a call. Leave a field empty for its default."
                : "This profile has no turn detection. The settings are kept for a profile that has."}
            </p>
            {timingFields.map((field) => (
              <Input
                key={field}
                label={TIMING[field].label}
                description={`${TIMING[field].help} Default ${secondsText(data.timing_defaults[field])} s.`}
                type="text"
                inputMode="decimal"
                value={form.timing[field]}
                onChange={(event) => setTiming(field, event.target.value)}
                placeholder={secondsText(data.timing_defaults[field])}
                error={timingErrors[field] ?? undefined}
              />
            ))}
          </Panel>

          <Panel id="todo-file" title="Todo file">
            <Input
              label="File on this Mac"
              description="Any existing .md file on the Mac the server runs on. The todo tools edit it. Leave empty for none."
              value={form.notes_file}
              onChange={(event) => set({ notes_file: event.target.value })}
              placeholder="/Users/you/Notes/todo.md"
              spellCheck={false}
              autoCapitalize="off"
              error={data.notes_file_gone && form.notes_file === data.notes_file ? "The saved file is gone. Enter another." : undefined}
            />
          </Panel>

          <Panel id="healthsync" title="HealthSync">
            <Input
              label="Server URL"
              description="Where meals and workouts are saved."
              type="url"
              value={form.healthsync_url}
              onChange={(event) => set({ healthsync_url: event.target.value })}
              placeholder="http://127.0.0.1:8765"
              spellCheck={false}
              autoCapitalize="off"
            />
            <Input
              label="Token"
              description={data.healthsync_token_set ? "A token is saved. It is never shown." : "No token is saved."}
              type="password"
              value={form.healthsync_token}
              onChange={(event) => set({ healthsync_token: event.target.value })}
              autoComplete="new-password"
              disabled={form.clear_healthsync_token}
              placeholder={data.healthsync_token_set ? "Leave empty to keep the saved token" : "Not set"}
            />
            {data.healthsync_token_set ? (
              <Checkbox
                label="Remove the saved token"
                checked={form.clear_healthsync_token}
                onCheckedChange={(on) => set({ clear_healthsync_token: on, healthsync_token: "" })}
              />
            ) : null}
          </Panel>

          <Panel id="time-zone" title="Time zone">
            <Combobox
              label="Your time zone"
              description={'Used for meal times, "today", and the weeks on the Calls page.'}
              items={[SERVER_ZONE, ...data.time_zones]}
              value={form.time_zone || SERVER_ZONE}
              onValueChange={(value) => set({ time_zone: !value || value === SERVER_ZONE ? "" : String(value) })}
            >
              <Combobox.TriggerInput placeholder="Search time zones" />
              <Combobox.Content>
                <Combobox.Empty />
                <Combobox.List>{(zone: string) => <Combobox.Item key={zone} value={zone}>{zone}</Combobox.Item>}</Combobox.List>
              </Combobox.Content>
            </Combobox>
          </Panel>

          <Panel id="weather" title="Weather">
            <Input
              label="Place"
              description="Used when you name no place. Its name and coordinates are sent to Open-Meteo. Leave empty and WatchTalk asks for a city."
              value={form.weather_place}
              onChange={(event) => set({ weather_place: event.target.value })}
              placeholder="City, State or Country"
              maxLength={100}
            />
            <Select
              label="When you name no day"
              items={WEATHER_DAYS}
              value={form.weather_days}
              onValueChange={(value) => set({ weather_days: value ?? form.weather_days })}
            />
            <Select
              label="Units"
              items={WEATHER_UNITS}
              value={form.weather_units}
              onValueChange={(value) => set({ weather_units: value ?? form.weather_units })}
            />
          </Panel>

          <Panel id="chores" title="Chores" note={data.chores_sign_in_set ? undefined : "No Google sign-in"}>
            <p className="form-help">
              {data.chores_sign_in_set
                ? "The Google Sheet the chore tools log to and read from. Ranges are in A1 notation, and each starts with its header row."
                : "The server's .env has no Google sign-in (WATCHTALK_GSUITE_*), so the chore tools cannot reach the sheet yet."}
            </p>
            <Input
              label="Spreadsheet"
              description="Its link or its ID."
              value={form.chores_sheet}
              onChange={(event) => set({ chores_sheet: event.target.value })}
              placeholder="https://docs.google.com/spreadsheets/d/…"
              spellCheck={false}
              autoCapitalize="off"
            />
            <Input
              label="Chore list"
              description="One column of chore names."
              value={form.chores_list_range}
              onChange={(event) => set({ chores_list_range: event.target.value })}
              placeholder="chores!B:B"
              spellCheck={false}
              autoCapitalize="off"
            />
            <Input
              label="Log"
              description="Two columns, chore and date. New entries go first, under the header."
              value={form.chores_log_range}
              onChange={(event) => set({ chores_log_range: event.target.value })}
              placeholder="chores_dtl!A:B"
              spellCheck={false}
              autoCapitalize="off"
            />
            <Input
              label="Cadence (optional)"
              description="One column of days between completions, on the same rows as the chore list. Without it, WatchTalk cannot say what is due."
              value={form.chores_cadence_range}
              onChange={(event) => set({ chores_cadence_range: event.target.value })}
              placeholder="chores!C:C"
              spellCheck={false}
              autoCapitalize="off"
            />
          </Panel>

          <EluvixPanel
            data={data}
            url={form.eluvix_url}
            apiKey={form.eluvix_api_key}
            clearApiKey={form.clear_eluvix_api_key}
            tier={form.eluvix_tier}
            memoryOn={form.eluvix_memory_on}
            onChange={(change) => set(change)}
          />

          <Panel id="tools" title="Tools" note={data.tools.length ? `${form.tools.length} of ${data.tools.length} on` : undefined}>
            <p className="form-help">What WatchTalk may do during a call. Turn one off and WatchTalk cannot use it.</p>
            {data.tools.length ? (
              <div className="tool-grid">
                {data.tools.map((tool) => (
                  <Checkbox key={tool.name} label={words(tool.name)} checked={form.tools.includes(tool.name)} onCheckedChange={(on) => setTool(tool.name, on)} />
                ))}
              </div>
            ) : (
              <p className="form-help">This profile has no tools.</p>
            )}
          </Panel>
        </form>

        <CheckInsPanel />

        <RecordingsPanel />

        <div className="save-bar">
          <Button type="submit" form={FORM_ID} variant="primary" loading={save.isPending}>Save settings</Button>
          <span className="save-result" role="status">
            {save.isError ? <span className="save-error"><WarningIcon size={16} aria-hidden /> Not saved: {save.error.message}</span> : null}
            {save.isSuccess ? <span className="save-done"><CheckCircleIcon size={16} weight="fill" aria-hidden /> Settings saved.</span> : null}
          </span>
        </div>
      </div>
    </div>
  );
}

function EluvixPanel({
  data,
  url,
  apiKey,
  clearApiKey,
  tier,
  memoryOn,
  onChange,
}: {
  data: SettingsData;
  url: string;
  apiKey: string;
  clearApiKey: boolean;
  tier: string;
  memoryOn: boolean;
  onChange: (change: Partial<ReturnType<typeof formFromSettings>>) => void;
}) {
  const statusQuery = useQuery({
    queryKey: queryKeys.eluvixStatus.all,
    queryFn: api.eluvixStatus,
    enabled: false,
    retry: false,
  });

  const statusNote = statusQuery.data
    ? statusQuery.data.reachable
      ? statusQuery.data.local_zero_cost
        ? "Live · $0.00 local"
        : "Live · Cloud"
      : "Unreachable"
    : data.eluvix_key_set || data.eluvix_env_set
      ? "Configured"
      : undefined;

  return (
    <Panel id="eluvix" title="Eluvix" note={statusNote}>
      <p className="form-help">
        Route voice turns, speech-to-text, text-to-speech, and thread summaries through Eluvix Switchyard and T5-gated sovereign memory.
      </p>
      <Input
        label="Gateway URL"
        description="Use https://127.0.0.1:3588 (never localhost:3588) or your Eluvix tailnet address."
        type="url"
        value={url}
        onChange={(event) => onChange({ eluvix_url: event.target.value })}
        placeholder="https://127.0.0.1:3588"
        spellCheck={false}
        autoCapitalize="off"
      />
      <Input
        label="API key"
        description={
          data.eluvix_key_set
            ? "An elx_ key is saved. It is never shown."
            : data.eluvix_env_set
              ? "Using WATCHTALK_ELUVIX_API_KEY from .env unless overridden here."
              : "Optional scoped elx_ key."
        }
        type="password"
        value={apiKey}
        onChange={(event) => onChange({ eluvix_api_key: event.target.value })}
        autoComplete="new-password"
        disabled={clearApiKey}
        placeholder={data.eluvix_key_set ? "Leave empty to keep the saved key" : "elx_..."}
      />
      {data.eluvix_key_set ? (
        <Checkbox
          label="Remove the saved Eluvix API key"
          checked={clearApiKey}
          onCheckedChange={(on) => onChange({ clear_eluvix_api_key: on, eluvix_api_key: "" })}
        />
      ) : null}
      <Select
        label="Switchyard routing tier"
        items={eluvixTierItems(data.eluvix_tiers)}
        value={tier}
        onValueChange={(value) => onChange({ eluvix_tier: value ?? tier })}
      />
      <Checkbox
        label="Sync conversation thread summaries to Eluvix sovereign memory"
        checked={memoryOn}
        onCheckedChange={(on) => onChange({ eluvix_memory_on: on })}
      />
      <div className="record-bar">
        <Button type="button" variant="secondary" loading={statusQuery.isFetching} onClick={() => void statusQuery.refetch()}>
          Check gateway
        </Button>
        {statusQuery.data ? (
          <span className="record-state">
            {statusQuery.data.reachable
              ? `${statusQuery.data.model_count} models · ${statusQuery.data.chosen_model ?? statusQuery.data.chosen_upstream ?? "auto"}${
                  statusQuery.data.local_zero_cost ? " ($0.00 local)" : ""
                }${statusQuery.data.memory_provider ? ` · memory: ${statusQuery.data.memory_provider}` : ""}`
              : statusQuery.data.error ?? "Gateway unreachable"}
          </span>
        ) : statusQuery.error ? (
          <span className="save-error">{statusQuery.error.message}</span>
        ) : null}
      </div>
    </Panel>
  );
}
