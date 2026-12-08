import type { Stages } from "./api.ts";

// MARK: - Stages

/** A part of the wait for a reply, as the bar shows it: Pipecat's part keys added together. */
export interface Segment {
  key: string;
  label: string;
  ms: number;
}

const SEGMENTS: { key: string; label: string; parts: string[] }[] = [
  { key: "silence", label: "Waiting for silence", parts: ["endpointing_wait"] },
  { key: "stt", label: "Speech to text", parts: ["transcription"] },
  { key: "turn", label: "End of turn", parts: ["turn_detection", "turn_completion", "waiting_for_user"] },
  { key: "model", label: "Model", parts: ["llm_inference", "awaiting_speakable_text", "llm_tool_call", "function_handler"] },
  { key: "tts", label: "Text to speech", parts: ["sentence_aggregation", "speech_synthesis"] },
];
const KNOWN_PARTS = new Set(SEGMENTS.flatMap((segment) => segment.parts));

/**
 * The typical (p50) time of each part, in the order it happens. Parts are
 * summed from their own p50s, so the bar is a picture of where time goes,
 * not a reply that happened; the reply's own p50 is shown beside it.
 */
export function segments(stages: Stages | undefined): Segment[] {
  if (!stages?.["reply_ms"]) return [];
  const ms = (part: string) => stages[`${part}_ms`]?.p50 ?? 0;
  const found = SEGMENTS.map((segment) => ({ key: segment.key, label: segment.label, ms: segment.parts.reduce((sum, part) => sum + ms(part), 0) }));
  const other = Object.keys(stages)
    .filter((name) => name.endsWith("_ms") && !["reply_ms", ...AGENT_VALUES].includes(name) && !KNOWN_PARTS.has(name.slice(0, -3)))
    .reduce((sum, name) => sum + (stages[name]?.p50 ?? 0), 0);
  return [...found, { key: "other", label: "Other", ms: other }].filter((segment) => segment.ms > 0);
}

const AGENT_VALUES = ["llm_ttft_ms", "model_ms", "tool_ms", "load_ms", "prompt_eval_ms", "eval_ms"];

/** What each stage value is, in plain words, and its unit. Unknown names fall back to their own words. */
const NAMES: Record<string, string> = {
  reply_ms: "Whole wait, from your last word",
  endpointing_wait_ms: "Waiting for silence",
  transcription_ms: "Speech to text",
  turn_detection_ms: "Checking you had finished",
  turn_completion_ms: "Model checking you had finished",
  waiting_for_user_ms: "Waiting for you to go on",
  llm_inference_ms: "Model, to its first words",
  awaiting_speakable_text_ms: "Model, before speakable text",
  llm_tool_call_ms: "Model choosing a tool",
  function_handler_ms: "Pipecat tool",
  sentence_aggregation_ms: "Waiting for a whole sentence",
  speech_synthesis_ms: "Text to speech, to first sound",
  output_transport_ms: "Sending the audio",
  pipeline_ms: "Between the steps",
  llm_ttft_ms: "Model's first token",
  model_calls: "Model calls in a turn",
  model_ms: "Model calls, all of them",
  tool_ms: "Tools",
  input_tokens: "Prompt tokens",
  output_tokens: "Tokens written",
  load_ms: "Loading the model",
  prompt_eval_ms: "Reading the prompt",
  eval_ms: "Writing tokens",
  tokens_per_s: "Tokens written per second",
};

export const stageName = (name: string) => NAMES[name] ?? name.replace(/_ms$/, "").replaceAll("_", " ");

export type Unit = "ms" | "count" | "rate";

export const stageUnit = (name: string): Unit => (name.endsWith("_ms") ? "ms" : name.endsWith("_per_s") ? "rate" : "count");

/** The values a table lists: everything but parts that never took a millisecond. */
export const stageRows = (stages: Stages) =>
  Object.entries(stages).filter(([name, value]) => stageUnit(name) !== "ms" || value.p90 > 0 || name === "reply_ms");
