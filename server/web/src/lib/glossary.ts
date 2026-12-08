import type { Targets } from "./api.ts";
import { formatSeconds } from "./format.ts";

// MARK: - Glossary

/** Every term the pages explain, in plain words. The numbers come from the server's targets. */
export type Term =
  | "turn" | "answered" | "speed" | "typical" | "slowest" | "judged" | "baseline" | "stopped" | "interrupted"
  | "release" | "replyBars" | "toolErrors" | "profile" | "commit" | "model" | "route"
  | "benchmark" | "benchmarkAnswered" | "benchmarkSpeed" | "nearbyVoices" | "counters" | "stages";

export interface Entry {
  title: string;
  text: string;
}

export function glossary(targets: Targets): Record<Term, Entry> {
  const { watch, benchmark, min_week_turns: turns } = targets;
  const limit = formatSeconds(watch.p90_ms);
  return {
    turn: { title: "Turn", text: "One time you spoke and WatchTalk should have answered. If you hang up right after speaking, that one is not counted." },
    answered: {
      title: "Answers you",
      text: `How many of your turns got a spoken reply. Goal: ${watch.answer_pct}% or more in a week. A reply you talk over still counts as answered.`,
    },
    speed: {
      title: "Starts quickly",
      text: `The wait from when you stop speaking to the reply's first sound. We use the time 9 in 10 replies beat (called p90), so one slow reply does not decide the week. Goal: under ${limit}. It is measured on the server, so on the Watch it is a little longer.`,
    },
    typical: { title: "Typical wait", text: "Half of the replies start faster than this and half slower. Also called p50." },
    slowest: { title: "Slowest reply", text: "The longest wait of any reply in the week." },
    judged: {
      title: "Why a week needs 20 turns".replace("20", String(turns)),
      text: `With only a few turns, one slow reply would decide the result. Until a week has ${turns}, its numbers are shown but no goal is marked met or missed. Make more calls and it fills in.`,
    },
    baseline: {
      title: "Baseline",
      text: `The first week with ${turns} turns. Later weeks are compared with it. A week is marked worse when 9 in 10 replies start more than ${formatSeconds(watch.p90_flag_ms)} later than then, or the answered share drops more than ${watch.answer_flag_points} points.`,
    },
    stopped: { title: "Stopped before answering", text: "WatchTalk heard a sound, often a voice nearby, and dropped its answer before saying anything. These turns count as not answered." },
    interrupted: { title: "Interrupted", text: "WatchTalk was speaking and stopped because it heard someone. It may have been you talking over it, or a voice nearby." },
    release: {
      title: "Release",
      text: "A new version: the first Watch call that reached another server commit or came from another Watch app version. It is dated by that call, not by the install. Calls that did not record a commit cannot show one.",
    },
    replyBars: { title: "Reply waits", text: `One bar per reply, in order. A taller bar is a longer wait. The dashed line is the ${limit} goal. Green is under it, orange is over it.` },
    toolErrors: { title: "Tool errors", text: "Times a tool, such as the todo list or meal log, failed or took too long." },
    profile: { title: "Profile", text: "The set of models the server ran with, such as local." },
    commit: { title: "Server commit", text: "The version of the server's code that handled the call. Compare versions to see what a change did." },
    model: { title: "Model", text: "The language model that wrote the replies." },
    route: { title: "Route", text: "How the Watch reached the server: over the internet through the Cloudflare Tunnel, or over Tailscale through the iPhone." },
    benchmark: { title: "Benchmark", text: "The same recorded speech, played to the server each time. The room and the speaker never change, so if a result drops, a code or model change caused it." },
    benchmarkAnswered: { title: "Answered", text: `Every question must get a reply: ${benchmark.answer_pct}%.` },
    benchmarkSpeed: {
      title: "Starts within",
      text: `9 in 10 replies start within this time. Goal: under ${formatSeconds(benchmark.p90_ms)}. It is also flagged when it is more than ${formatSeconds(benchmark.p90_flag_ms)} slower than the first batch.`,
    },
    nearbyVoices: {
      title: "Nearby voices",
      text: `A question with two people talking nearby. WatchTalk does not handle this well yet, so there is no goal. It is flagged when under ${benchmark.nearby_voices_flag_pct}% of turns are answered.`,
    },
    stages: {
      title: "Where the time went",
      text: "The wait for a reply, split into its steps: waiting for you to go quiet, speech to text, checking you had finished, the model, and text to speech. Each step shows its typical time, so a slower model or voice shows up as a longer piece. Compare batches with different models to pick the fastest.",
    },
    counters: { title: "Watch counters", text: "Technical counts the Watch sends when the call ends. Useful when a call sounded wrong; safe to ignore otherwise." },
  };
}
