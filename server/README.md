# WatchTalk server

Pipecat voice agent that serves wire protocol v1 at `/ws`
([SPEC section 6](../docs/SPEC.md#6-websocket-wire-protocol-version-1)). The
provider is chosen by a profile; the Watch never sees which one.

```text
[Watch] -wss /ws-> [FastAPI + Pipecat WebSocket transport + WatchTalkSerializer] -> [profile pipeline]
```

## Setup

Python is managed with [uv](https://docs.astral.sh/uv/). Dependencies are
pinned in `uv.lock`; nothing is installed into the system Python.

```sh
cd server
uv sync --frozen
cp .env.example .env      # git-ignored; fill in the values
openssl rand -base64 32   # one bearer token per Watch, comma-separated in WATCHTALK_TOKENS
uv run watchtalk-server   # serves ws://127.0.0.1:8765/ws (WATCHTALK_HOST / WATCHTALK_PORT)
```

`GET /healthz` answers `{"status": "ok", "version": "0.1.0", "commit": "86e7017"}`
without authentication: the release (`version` in `pyproject.toml`) and the
commit it runs (`-dirty` when its files differ, `unknown` outside git without a
stamp). The startup log line and the web app's header show the same two.

## Profiles

`WATCHTALK_PROFILE` in `.env` names `profiles/<name>.toml`. Restarting with
another value switches profile; nothing else changes. Every model runs on
this Mac; there are no hosted-provider profiles or keys.

| Profile | Kind | Pipeline |
| --- | --- | --- |
| `local` | `pipeline` | MLX Whisper STT -> Ollama agent with tools (`qwen3.6:35b-mlx`) -> Kokoro TTS, Silero VAD + Smart Turn. See [Local profile](#local-profile) and [Agent and tools](#agent-and-tools) |
| `eluvix` | `pipeline` | Sovereign Eluvix gateway (`/api/v1/audio/transcriptions` -> Switchyard `EluvixChatModel` + tools & memory -> `/api/v1/audio/speech`), Silero VAD + Smart Turn. See [Eluvix profile](#eluvix-profile) |
| `fake` | `fake` | **Development and tests only.** Silero VAD; answers each turn with a 3 s chime. No network |

A profile sets `kind`, `system_prompt_file` (here `prompts/agent.md`),
`greeting`, `acknowledgment` (the phrase spoken as soon as a call connects,
see [Behavior notes](#behavior-notes)), `max_duration_seconds`, `allow_transcripts`, and per-service
sections. Each service section names its Pipecat service (`service`), an
optional `params` table of other constructor arguments (for example
Ollama's `base_url`), and a `settings` table passed to that service's
`Settings` (model, voice, ...). Supported service names are listed in
`watchtalk_server/pipelines.py` (`SERVICES`).

### Voices

A profile may offer voices the Watch can choose from (SPEC 6.5, 8.3):

```toml
default_voice = "af_heart"
voices = [
  { id = "af_heart", name = "Heart (US)" },
  { id = "bm_george", name = "George (UK)" },
]
```

```text
[profile voices] -> GET /voices, session.ready {voices, voice} -> [Watch: Settings > Voice] -> session.start {voice}
                    GET /voices/{id}/sample -> WAV of the preview line, made once per voice
```

The `id` goes to the TTS service as its `voice` setting and replaces any voice in
the service settings; the Watch shows only `name`. `local` offers Kokoro's
28 English voices; `fake` offers a low and a high chime. A `pipeline`
profile can also change voice during a call (`voice.set`, with an optional
spoken preview). A profile without `voices` keeps its service settings' voice and
offers no choice. The session summary logs the voice id in use and
`voice_changes`.

`GET /voices` and `GET /voices/{id}/sample` (SPEC 6.12) need the same bearer
token as `/ws`; the Cloudflare Tunnel routes `/voices/...` as well as
`/ws` (the tunnel's ingress rules). A sample takes about a second the first time (Kokoro on this
Mac) and is served from memory after that; restarting the server clears
them. For example:

```sh
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8766/voices/bm_george/sample -o george.wav
```

## Local profile

`WATCHTALK_PROFILE=local` runs every model on this Mac; no audio leaves the
machine. It needs Apple Silicon (MLX Whisper) and
[Ollama](https://ollama.com).

```text
[Watch audio] -> [Silero VAD + Smart Turn] -> [MLX Whisper large-v3-turbo] -> [agent: Ollama qwen3.6:35b-mlx + tools] -> [Kokoro, af_heart by default] -> [Watch audio]
```

```sh
ollama pull qwen3.6:35b-mlx   # 23 GB
cd server && uv sync --frozen
uv run watchtalk-server       # with WATCHTALK_PROFILE=local in .env
```

- First start downloads the Whisper model (about 1.6 GB, Hugging Face cache)
  and Kokoro (about 350 MB, `~/.cache/pipecat/kokoro-onnx`).
- At startup the server loads Whisper and the Ollama model before it
  accepts sessions, so the first turn does not wait for either. It also has
  Ollama read the agent's prompt and tools (about 2 600 tokens, 2.3 s when
  cold) with two one-token turns. After one turn Ollama's MLX cache holds
  nothing a turn with other words can reuse; after two it keeps the shared
  part. The first start after a change to the prompt, the tools or the
  settings page's tools is a few seconds longer.
  The server refuses to start, naming the `ollama pull` command, if Ollama
  is not running or the model is missing.
- Requests ask Ollama to keep the model loaded (`keep_alive = -1`), which
  holds about 24 GB of memory until `ollama stop qwen3.6:35b-mlx` or an
  Ollama restart. They also turn off the model's thinking pass
  (`reasoning = false`) and cap replies at 512 tokens (`num_predict`).
- Another Ollama model is a one-line change to `[llm.params] model` in
  `profiles/local.toml`. Check that it calls tools first (see below).

Measured on an M1 Ultra (128 GB) on 2026-11-16, test client over
`localhost` (not a Watch):

| Stage | Time |
| --- | --- |
| Whisper, 2.5 s question | 0.25 s (3.8 s cold, which the startup warm-up absorbs) |
| Ollama `qwen3.6:35b-mlx`, first token | 90–540 ms, about 110 ms typical (`gemma4:12b-mlx`: about 190 ms) |
| Kokoro, one sentence | 0.5 s |
| Server `first_audio_ms`, end of speech to first reply audio | p50 1255 ms, p90 2054 ms over 5 turns, including a barge-in |

## Eluvix profile

`WATCHTALK_PROFILE=eluvix` routes STT, TTS, LLM inference, and long-term
memory through a local or tailnet [Eluvix Sovereign AI OS](https://127.0.0.1:3588)
Switchyard gateway (`profiles/eluvix.toml`), keeping zero-cost local inference by
default (`auto` / `eluvix/fast-local`) while enabling specialist escalation and
T5-gated episodic memory.

- Configure `WATCHTALK_ELUVIX_URL` (always use `127.0.0.1`, never `localhost`, to
  avoid HTTP 301 redirects on POST requests) and `WATCHTALK_ELUVIX_API_KEY` in
  `.env` or on the dashboard's Settings page.
- Enables four sovereign tools alongside all workspace tools: `remember_fact`,
  `recall_memory`, `ask_eluvix`, and `eluvix_status`, plus automatic thread summary
  sync to `/api/v1/memory` when Eluvix memory sync is enabled.
- Supports per-call routing tier overrides via `session.start` `options.tier`
  (selected on Wear OS under Settings > Agent > Routing Tier) and emits live
  `agent.route` frames (`upstream`, `model`, `tier`, `local`, `cost_usd`).
- For multi-user deployments with [VoxNexus](../voxnexus/README.md), Headscale,
  and Axonwall OpenLDAP, set `WATCHTALK_TENANTS_DIR` and
  `WATCHTALK_ADMIN_TOKEN`: each paired Watch receives a SHA-256 hashed bearer
  token bound to its own isolated workspace and scoped Eluvix `elx_` key.

## Agent and tools

`[llm] service = "ollama-agent"` (SPEC 8.5) runs a LangChain agent on Ollama
in place of the plain LLM, so the model can call tools. The `local` profile
uses it:

```toml
[llm]
service = "ollama-agent"
tools = ["log_meal", "list_meals", "delete_meal", "move_meal", "meal_summary", "log_workout", "list_workouts", "delete_workout", "workout_summary", "add_todo", "complete_todo", "list_todos", "weather", "wikipedia", "log_chore", "change_chore", "chore_status", "check_domains"]   # names from watchtalk_server/tools.py
tool_timeout_seconds = 10
max_model_calls = 4        # per turn; each tool round is one more
tool_cue_after_ms = 1500   # "One sec." when no answer text or tool has come by then; 0 = no lines at all
[llm.params]               # ChatOllama arguments (native API, not /v1)
base_url = "http://127.0.0.1:11434"
model = "qwen3.6:35b-mlx"
num_predict = 512
reasoning = false
keep_alive = -1
```

```text
[user agg] -> [agent: model <-> tools] -> spoken answer -> [TTS]
                 | tool:<name>:<outcome>:<ms>ms, agent_first_text -> session summary timeline
```

- Tool cue (SPEC 8.5 rules 27-28): the agent says the tool's
  line ("On it.", "Checking.") the moment a turn's first tool starts, or
  "One sec." if no answer text or tool has come `tool_cue_after_ms` into
  the turn. One line per turn, none once answer text has streamed. The
  lines play from clips prepared with the acknowledgment.

- Only the model's answer is spoken; tool calls and results stay in the
  conversation context. A failed or timed-out tool gives the model an error
  result and the call goes on; a turn with no answer speaks a short apology.
- Reply speed (SPEC 8.5 rules 29-31): each token the model writes takes
  about 9 ms, and nothing is heard until the tool call, the answer's first
  piece and its Kokoro audio are done. So tool arguments stay short (a
  compact string per item, not an object; defaults left out), a successful
  tool result ends with a line asking for a short opening sentence, and
  `[tts] opening_clauses = true` cuts the opening at clauses.
- A tool is an async LangChain `@tool` in `watchtalk_server/tools.py`, registered
  in `TOOLS` with a one-line prompt hint in `HINTS`. Give every tool at least
  one argument: `qwen3.6` on Ollama writes unparseable calls for tools
  without arguments. Never log a tool's arguments or results.
- Structured input is a tool's arguments: give the tool a Pydantic
  `args_schema`, and LangChain sends invalid arguments back to the model to
  fix. Raise `toolkit.ToolInputError` for arguments that do not fit; its text
  reaches the model. For a decision the model makes from data the tool read
  (which section of a file), call `toolkit.structured` with a schema built
  from that data. List read-only tools in `READ_ONLY` so a failure is retried
  once; tools that write are not. The agent itself has no `response_format`:
  its answer is speech (SPEC 8.5).
- Raise `toolkit.ToolUnavailableError` when a service the tool needs is not
  set up or not answering; its text reaches the model and it is not retried.
- Meal tools (`watchtalk_server/meals.py`) log, list and delete meals in
  HealthSync, each item with the model's calorie estimate. Set the HealthSync
  URL and a token made with `pnpm -s token:create --user owner --label
  watchtalk` (HealthSync README) on the settings page; until then they say the
  meal was not saved. Times use the settings page's time zone.
  `meal_summary` answers "how many sandwiches this month" or "how many
  calories this week" from one range request, counting in code.
- Workout tools (`watchtalk_server/workouts.py`) log, list, delete and
  summarize workout sessions in HealthSync with the same URL and token:
  each session's exercises with optional sets, reps and detail, and a time
  range code works out from what was said. `workout_summary` answers "how
  many workouts this week" or "how many squats this month". Both tool sets
  share `watchtalk_server/healthsync.py`.
- Todo tools (`watchtalk_server/todos.py`) add todos to the `.md` file
  set on the settings page, under the heading or item the user names (else
  at the top), check items off or back, and read open items back. The
  user's words are matched to lines in code; the model never sees the
  file. Only the
  one line they add or change differs afterwards; with tracing on it gets a
  `v1` link to the turn's MLflow trace.
- The weather tool (`watchtalk_server/weather.py`) gives today, the next
  3 days or both from Open-Meteo (free for non-commercial use, no key).
  Set the place, the days said when you name none, and the units on the
  settings page. Only the place's name and coordinates are sent.
- The Wikipedia tool (`watchtalk_server/wikipedia.py`)
  looks a topic up on English Wikipedia's public API (no key) and reads the
  best match's lead, followed by the article's section names. The article
  stays in memory for the rest of the call, so a follow-up question reads
  the section it names or picks the matching paragraphs, with no request.
  Asked to read a section ("read the early life section"), the agent reads
  it word for word, about a minute at a time; "keep reading" goes on. A
  disambiguation page makes the agent ask which meaning. Only the topic is
  sent. A rate guard keeps requests under Wikimedia's limits (SPEC 8.5
  rule 43); set `WATCHTALK_WIKIPEDIA_CONTACT` in `.env` to a URL or email so
  Wikimedia can identify the server and allow more.
- Chore tools (`watchtalk_server/chores.py`) log a household chore to
  the owner's Google Sheet ("I changed the attic filter") and say when one
  was last done or which are overdue. Chores are not todos: each completion
  is a dated row appended to the log. "I did it on November 30" logs that
  day, and `change_chore` moves an entry to another day or removes it. Set the
  spreadsheet and its ranges (chore list, log, optional cadence) on the
  settings page, and the Google sign-in in `.env`: the `WATCHTALK_GSUITE_*`
  variables name the AWS Secrets Manager secret holding a service account
  key with domain-wide delegation, the AWS key pair that reads it, and the
  Workspace account it acts as (`fusetools`, scope `spreadsheets` only).
- The domain tool (`watchtalk_server/domains.py`) asks Namecheap whether domain
  names are free to register ("is acmewidgets dot io available?"), in one
  `namecheap.domains.check` request. A name without an ending is tried with
  `.com`, `.net`, `.org`, `.io`, `.ai`, `.co`, `.dev` and `.app`; a premium
  name comes with its price. It only checks; it never buys. Set
  `WATCHTALK_NAMECHEAP_API_USER`, `WATCHTALK_NAMECHEAP_API_KEY` and
  `WATCHTALK_NAMECHEAP_CLIENT_IP` (this Mac's public IPv4 address, whitelisted
  on Namecheap's API Access page) in `.env`. Only the names are sent.
- A tool whose answer needs more than two sentences gets its own closing line
  in `tools.REPLY_HINTS`, fixed or chosen from the result.
- Plain `service = "ollama"` with `[llm.settings]` (Pipecat's
  `OLLamaLLMService` on `/v1`) still works, without tools.

Measured on 2026-11-21 with the test client over `localhost` (spoken
questions made with `say`): the agent's first text arrives about 100 ms after
the LLM stage starts on a turn without a tool and about 460-580 ms on a turn
with one (a second model call). `first_audio_ms` stayed in the range of the
plain LLM on the same Mac; TTS of the first sentence (0.45-1.2 s) is most of
it. "What time is it" called `current_time` in 8 of 8 calls; a question
needing no tool called none.

## Test client

Streams a WAV file over the wire protocol like the Watch, records the reply,
checks the section 6.7 ordering rules, and prints a JSON summary (events,
turns, pacing, time to first audio, close code, violations). The token comes
from `WATCHTALK_TOKEN` or the first `WATCHTALK_TOKENS` entry in `.env`.
Through the Cloudflare Tunnel, also set `WATCHTALK_ACCESS_CLIENT_ID` and
`WATCHTALK_ACCESS_CLIENT_SECRET`.

```sh
uv run watchtalk-testclient --wav tests/fixtures/question.wav --out reply.wav
uv run watchtalk-testclient --wav tests/fixtures/question.wav --out reply.wav --barge-in-ms 800
uv run watchtalk-testclient --wav tests/fixtures/question.wav --after-speech mute
uv run watchtalk-testclient --url wss://host.example/ws --wav my-question.wav
uv run watchtalk-testclient --wav tests/fixtures/question.wav --resume
uv run watchtalk-testclient --wav tests/fixtures/question.wav --codec opus
```

`--barge-in-ms` talks over the first reply that many milliseconds after its
first audio; expect `playback.clear`, `agent.speaking.stopped`
(`interrupted`), then a new turn. `--after-speech mute` stops sending audio
after speaking, which exercises the uplink-gap rule (section 6.4).
`--codec opus` offers Opus (section 5.6) and, when the server picks it,
sends and receives Opus packets; the summary's `codec` shows what was used.
`--resume` drops the first connection without a close frame right after
`session.ready`, reconnects, and resumes the session before talking (section
6.11); the summary's `resumed` is `true` when the server resumed it. Run it
against the tailnet or tunnel URL to check that the route's proxy passes a
resume through. Any PCM16 WAV works; it is converted to 16 kHz mono.

## Tests

```sh
uv run pytest
uv run ruff check .
```

CI runs both on Linux, with `pnpm check` in `web/` (see "Releasing"). No test
needs Apple Silicon: the warm-up tests replace MLX Whisper with a stand-in.

Unit tests cover the protocol, turn and gap rules, auth, settings,
profile selection, the local profile's startup warm-up, and the latency
report (pipelines are built with dummy keys and no model files, no network). End to
end tests start the server on the `fake` profile and talk to it over real
WebSockets: authentication, every fatal start error and close code, size
limits, unknown and invalid messages, keepalive, hang-up, client drop,
server shutdown, a conversation with an interruption, a muted uplink, and
resuming a dropped session, and Opus both ways, including packets encoded
by the Watch. Session runs are tested against a stub MLflow server:
one run per session with its metrics and tags, a call unaffected with
MLflow down, and the benchmark tagging one run per fixture. The web app's API
 is tested for weekly pooling against `watchtalk-latency`, the targets,
the tunnel and host checks on every route and method, and MLflow down or silent during a call; the
import for running twice. `pnpm check` in `web/` runs the front end's. The
tests use a 2 s resume window.

### Regression suite

`watchtalk-eval` runs real requests from calls (`watchtalk_server/eval_cases.py`)
through the agent a call runs, with the same prompt, tool schemas and
middleware, against the model, and checks what it did: the tool and
arguments it chose, whether it asked first, and what it claimed. The tools
are stubs that answer a fixed result, so nothing is saved.

```text
eval_cases -> build_agent(profile prompt, stub tools) -> Ollama | --endpoint -> calls + reply -> checks -> pass rate, first-text ms
```

```sh
uv run watchtalk-eval --list
uv run watchtalk-eval                                   # 10 runs per case, about 10 minutes
uv run watchtalk-eval --runs 3 --case todo-ask --case meal-beers
uv run watchtalk-eval --speed --save evals/baselines/<name>.json      # keep a summary to compare against
uv run watchtalk-eval --speed --against evals/baselines/<earlier>.json
uv run watchtalk-eval --model qwen4:35b-a3b-q4_K_M --speed --against evals/baselines/<earlier>.json
uv run watchtalk-eval --endpoint http://127.0.0.1:8080/v1 --model qwen4 --param '{"reasoning_effort": "low"}'
```

- Run it with no call in progress: it shares Ollama with the server.
- `--model` runs another Ollama model; `--endpoint` any OpenAI-compatible
  server (llama-server), with `--param` fields added to each request, such
  as the reasoning level. `--param` alone changes `ChatOllama` arguments.
- `--speed` adds the model's own speed: cold prompt tokens per second,
  decode tokens per second, a cached prompt, a warm tool call, and memory.
- `--against` sets a saved summary beside this run, case by case; `--gate`
  exits 1 on a drop that run-to-run noise explains less than 1 time in 100:
  about 4.5 points overall, or one case going 10/10 to 4/10. Two runs of the
  same code differ by about a point overall and by up to 4 in 10 on one
  case, so a smaller drop says nothing on its own. A server release runs it against the last
  release's baseline in `evals/baselines/` (`/release`); the repository ships
  none, so the first release saves one.
- Each run's calls and replies go to `evals/runs/` (git-ignored); summaries
  hold counts, failure reasons and timings only.
- Timings leave out tool time: the stubs answer at once.

## Behavior notes

- **Turns and interruption.** The output transport reports bot started,
  bot stopped, and interruption events to the session, which sends
  `agent.speaking.*` and `playback.clear` on the same lock as the audio.
  Audio is only sent inside an open turn, so audio of an interrupted turn
  that was already queued is dropped.
- **Uplink gaps.** An uplink gap longer than 200 ms is fed to the pipeline as
  silence, for local VAD and for the provider's VAD alike.
- **Pacing.** Downlink audio leaves in 40 ms frames at real time (at most
  one frame ahead).
- **Authentication.** `Authorization: Bearer <token>` on the upgrade, compared
  in constant time against every configured token; anything else gets HTTP
  401 before the upgrade. Tokens are never read from the URL.
- **Failed-attempt limit.** After `WATCHTALK_AUTH_FAILURE_LIMIT` failed token
  checks (default 5) from one client within
  `WATCHTALK_AUTH_FAILURE_WINDOW_SECONDS` (default 60), every upgrade from that
  client gets HTTP 429 with `Retry-After`, including one with a valid token,
  until the failures age out. Requests through the Cloudflare Tunnel are keyed
  by `CF-Connecting-IP`, which Cloudflare's edge sets; everything else
  (`tailscale serve`, local processes) shares the loopback peer address, so
  the tailnet route has one shared limit.
- **Resume.** A ready session whose socket drops without `session.end` waits
  `WATCHTALK_RESUME_WINDOW_SECONDS` (default 30) for the Watch to reconnect
  with its `resume_token`; meanwhile the agent's turn is interrupted and
  nothing is sent. Without a resume it ends as a client drop, so its summary
  line appears only after the window. The summary counts `resumes`
  (section 6.11).
- **Opus.** When the client offers it in `options.audio_codecs`, the
  session sends and receives 20 ms Opus packets (PyAV's libopus, installed
  with faster-whisper) instead of PCM; the pipeline still sees PCM.
  `WATCHTALK_AUDIO_CODECS=pcm_s16le` turns it off. The summary records the
  `codec` (section 5.6).
- **Acknowledgment.** On a profile with `acknowledgment = true`
  (`local`), each call the wearer starts hears a short fixed
  phrase ("Hail, my lord" by default) right after `session.ready`, before
  saying anything. The clips are synthesized by the profile's TTS in every
  offered voice once the server is listening, then the slow-turn lines
, in the background (about 70 s in all for Kokoro's 28 voices, the
  call's last voice and the default voice first), and kept in memory, so
  no model or TTS runs during the call. A call whose voice is not ready yet starts silently.
  Speaking over it interrupts it like any reply. Ring calls keep their
  greeting. Switch it off or change the phrase on the settings page.
- **Shutdown.** SIGINT or SIGTERM sends `session.end` (`server_shutdown`) and
  closes each session with 1000.

## Agent-initiated calls

The server can ring the Watch with a PushKit VoIP push through APNs
([SPEC 4.7 and 6.13](../docs/SPEC.md#47-incoming-calls-19)). The Watch
registers its token with `PUT /push/voip` between calls; `watchtalk-ring` sends
the push, and the agent speaks first when the call is answered.

```text
[watchtalk-ring] -> POST /calls -> APNs (voip) -> [Watch rings] -> answer -> /ws (options.call_id)
```

1. In the Apple Developer account, Certificates, Identifiers & Profiles >
   Keys: create a key with Apple Push Notifications service (APNs), Sandbox
   & Production. Download the `.p8` once and note its Key ID.
2. Keep the key outside git, readable only by you, for example
   `mkdir -p ~/.config/watchtalk && mv ~/Downloads/AuthKey_<KEYID>.p8 ~/.config/watchtalk/ && chmod 600 ~/.config/watchtalk/AuthKey_<KEYID>.p8`.
3. In `.env` set all four, or none to turn ringing off:

   | Variable | Value |
   | --- | --- |
   | `WATCHTALK_APNS_KEY_FILE` | Path to the `.p8` (`~` allowed) |
   | `WATCHTALK_APNS_KEY_ID` | The key's 10-character Key ID |
   | `WATCHTALK_APNS_TEAM_ID` | The team ID (as in `Config/Signing.local.xcconfig`) |
   | `WATCHTALK_APNS_BUNDLE_ID` | The Watch app's bundle ID, `<prefix>.watchtalk.watchkitapp`; the server appends `.voip` |

4. Restart the server, open the Watch app once (it registers its token;
   the log shows `VoIP push token registered`), then ring it:

```sh
uv run watchtalk-ring   # POST /calls on WATCHTALK_HOST:WATCHTALK_PORT with the first WATCHTALK_TOKENS entry
```

`watchtalk-ring` prints the call id and how many devices APNs accepted, or the
error: `push_not_configured` (no APNs settings), `no_device` (the Watch has
not registered), `busy` (a call is running), or APNs reasons such as
`BadDeviceToken` or `InvalidProviderToken`. Tokens are kept in
`WATCHTALK_PUSH_STORE` (default `~/.local/state/watchtalk/push-devices.json`,
outside the repository); TestFlight builds register `production` tokens,
Xcode builds `development` ones.

### Voicemail

A ring sent with a reason opens the call with it when answered; when the
Watch declines it, or it rings out, the agent leaves a short voicemail
([SPEC 6.14](../docs/SPEC.md)). The Watch shows a `Missed call`
notification, plays the voicemail, and can call back with it in context.

```text
[watchtalk-ring --reason] -> ring -> missed / 60 s -> write (agent model) -> speak (TTS) -> store -> alert push
[Watch: Call back] -> /ws (options.voicemail_id) -> the agent continues from its message
```

```sh
uv run watchtalk-ring --reason "Your 3pm moved to 4. Want me to move the gym to tomorrow?"
```

- A ring without `--reason` leaves no voicemail; neither does a refused
  (`busy`) or undelivered ring.
- The `ollama-agent` model writes the voicemail (at most 40 words) from the
  reason; other profiles, or a model that fails, use the reason as it is.
  The profile's own TTS speaks it in the last call's voice.
- Up to eight voicemails are kept, each for 24 hours, in
  `WATCHTALK_VOICEMAIL_STORE` (default `~/.local/state/watchtalk/voicemail/`); a
  ninth deletes the oldest, and calling back or deleting one on the Watch
  removes only that one.
- The notification uses the Watch's alert token (`PUT /push/alert`), kept
  next to the VoIP store in `push-alert-devices.json`. Its text is a
  40-character preview; the full voicemail never goes through APNs.
- Behind the Cloudflare Tunnel, the Watch also needs `/push/alert`,
  `/voicemail`, `/voicemails` and `/calls/<id>/missed` published (see "Cloudflare Tunnel");
  `POST /calls` itself stays local.

### Scheduled calls

The server rings on its own at set times when a condition holds (SPEC
6.16). Settings > Scheduled calls lists them; New call adds one. Each has a
name, weekdays, what it rings for (Always; Meal not logged, checked at the
end of each meal window; No workout in N days; Chore due, by the chore
sheet's cadence), its times, the caller title on the ring screen, the
prompt the call opens with and the voicemail left when it is missed.

```text
[check time] -> condition holds? (code: HealthSync, chore sheet, or always) -> ring {prompt} -> answered / missed -> voicemail -> call back
                                                                             -> agent logs it -> closed -> next check
```

- Meals and Workouts are there by default and need the HealthSync URL and
  token in Settings; Chore due calls need the chore sheet; every call needs
  APNs set up (above). Without them a check rings nobody and the panel
  shows why.
- Each check runs once a day, also across a restart; one found up to 30
  minutes late still runs. A ring refused because a call is open is tried
  again every 10 minutes, up to 3 times.
- "Ring now" rings with a call's texts at once, without its condition, to
  try it.
- Calls are saved in `check-ins.local.json` (git-ignored) next to
  `settings.local.json`; what has run is in `WATCHTALK_CHECK_IN_STATE`
  (default `~/.local/state/watchtalk/check-ins.json`).

## Logging

Default level `INFO`. Each session logs one `session_summary` line:
`session_id`, profile, client info, duration, `first_audio_ms` (per turn,
from the server's end-of-user-speech decision to the turn's first downlink
frame), interruption count, who ended it, the close code, the route it came
in on (`route`: `cloudflare_tunnel`, `tailscale_serve`, `proxy` or `direct`),
and the counts of model-turn outcomes (`quality`, see
[Session runs](#session-runs-mlflow)). Audio,
transcripts, prompts, and tokens are not logged at `INFO`, and uvicorn's
request lines (which include query strings) are off. With the agent the
timeline also has `agent_first_text`, `tool:<name>:<outcome>:<ms>ms` and
`agent_error:<type>`; tool arguments and results are never logged.

The summary also says where each model turn's time went (`stages`),
and names each service's model (`models`), so models can be compared:

```text
[user silent] -> silence wait -> STT -> turn check -> model (first words) -> TTS (first sound) -> first audio
                                                      +- model calls: first token, tokens, Ollama load/prompt/write times
```

Each `stages` entry is one model turn: `reply_ms` (from when the user fell
silent to the first audio frame) and its `parts` from Pipecat's
`UserBotLatencyObserver` (`endpointing_wait`, `transcription`,
`turn_detection`, `llm_inference`, `speech_synthesis`, ...; they add up to
`reply_ms`), the agent's `calls` (each model call's `call_ms`, `ttft_ms`,
`input_tokens`, `output_tokens`, and Ollama's `load_ms`, `prompt_eval_ms`
and `eval_ms`), and `tool_ms`. Numbers only.

`watchtalk-latency` reads saved server logs and prints, per profile, the
number of turns and the p50 and p90 (nearest rank) of `first_audio_ms`, and
the answer rate and false cancels over the same sessions, for
device check D5 ([DEVICE_TESTING.md](../docs/DEVICE_TESTING.md#d5-latency-20-turns-per-profile)):

```sh
uv run watchtalk-latency --platform watchOS --last 20 ~/watchtalk-logs/local.log
uv run watchtalk-latency --stages ~/Library/Logs/WatchTalkServer/server.log
```

Sessions are grouped by profile and LLM (`local (qwen3.6:35b-mlx)`), so a
model swap reads as its own row. `--stages` adds each stage's p50 and p90
over the turns: STT, turn check, model, TTS, the model's first token,
tokens written per second, and the rest.

`WATCHTALK_LOG_LEVEL=DEBUG` is the debug option. It turns on Pipecat's debug
output, which **includes prompts, LLM context, and transcripts**, and
uvicorn's request lines. Use it only locally.

## Agent traces (MLflow)

Opt-in (SPEC 8.6): set `WATCHTALK_MLFLOW_TRACKING_URI` and every agent turn
becomes one trace in that MLflow server, with the prompt and history, each
model call with its token counts, each tool call with its arguments and
result, and the spoken answer. A call's turns group under its session id.

```text
[agent turn] -> span "turn" -> autolog: model -> tool -> model -> [MLflow :5050]
```

```sh
WATCHTALK_MLFLOW_TRACKING_URI=http://127.0.0.1:5050
WATCHTALK_MLFLOW_UI_URL=http://<Tailscale IP>:5050   # base of trace links; default the tracking URI
WATCHTALK_MLFLOW_EXPERIMENT=watchtalk                   # default
```

- Traces contain the conversation, unlike the log. Point this only at your
  own server; the test Mac's is a docker-compose stack.
- Telemetry: the server switches MLflow's vendor telemetry off before
  importing it. Off (no URI), MLflow is not imported at all.
- An unreachable server never holds up a call: the server logs one warning
  at startup and tries again at a later session start (at most once a
  minute). Traces are sent in the background; a lost one logs a warning.
  MLflow does not retry: if the server fails the final upload (seen once
  as HTTP 502), the trace keeps its spans but loses its metadata, so it
  shows outside its session.
- Each trace's `watchtalk.outcome` attribute is `answered`, `no_answer`,
  `error:<type>` or `interrupted` (barge-in while the agent was still
  running; talking over a finished answer's playback leaves `answered`).
  An interrupted turn's unfinished spans (the model call, the agent run)
  are ended as errors, so it stays under its session.
- Tools: `runtime.context.trace_link()` (with a `runtime: ToolRuntime[AgentContext]`
  argument) is a link to the running turn's trace, for saving next to what
  the tool writes. `None` with tracing off.

## Session runs (MLflow)

With `WATCHTALK_MLFLOW_TRACKING_URI` set (as for traces), every session also
becomes one MLflow run in its own experiment, so call quality can be
followed over time (SPEC 8.8). Runs hold only the content-free session
summary, never audio, transcripts, prompts, or tokens.

```text
[session ends] -> session_summary log line
               -> background task -> MLflow REST -> run in "watchtalk-sessions" (metrics + tags)
```

```sh
WATCHTALK_MLFLOW_SESSIONS_EXPERIMENT=watchtalk-sessions   # default
```

Per model turn (one `llm_started` to the next), from the timeline:

| Outcome | Rule |
| --- | --- |
| answered | `bot_started` before any `interrupted` |
| false cancel | `interrupted` before `bot_started` |
| unfinished | neither, and the session ended < 2 s later (hang-up); not counted |
| unanswered | neither |

An answered reply interrupted while playing is also counted as cut off
(`cut_off_replies`).

- `first_audio_ms`: every reply's time, one step per reply, so a week's p90
  can be pooled.
- Metrics: `answer_rate`, `false_cancel_rate`, `model_turns`, `answered`,
  `cut_off_replies`, `false_cancels`, `unanswered`, `unfinished_turns`,
  `first_audio_p50_ms` / `p90` / `max`, `duration_s`, `close_code`,
  `interruptions`, `resumes`, `voice_changes`, `tool_calls`, `tool_errors`,
  `agent_errors`, and the Watch's counters as `watch_<key>`
  (`watch_stall_rebuilds`, `watch_decode_failures`, `watch_media_resets`, ...).
- Tags: `profile`, `kind`, `stt`, `llm`, `tts` models,
  `server_sha` (`-dirty` when the server's files differ from the commit,
  `unknown` without git or a stamp, see
  [Stamping by hand](#stamping-by-hand)),
  the client's `app`, `app_version`, `platform`, `os_version`,
  `device_model`, `route`, `origin`, `codec`, `voice`, `ended_by`,
  `end_reason`, `source` (`watch`, `testclient`, `benchmark`), and for
  benchmark runs `fixture` and `benchmark`.
- A run is sent after the call, in the background, one 3 s attempt per
  request; an unreachable MLflow costs one warning per session and never
  touches a call. `mlflow-tracing` has no run API, so the server uses
  MLflow's REST API through `httpx`.

The web app ([below](#web-app)) shows these runs by week against the targets.
In the MLflow UI, open the `watchtalk-sessions` experiment, switch to the
chart view, and add a **Line chart** with X axis **Time (wall)** and Y
axis `answer_rate` (or `first_audio_p90_ms`): each session is one point
at its time. MLflow does not total a week. Filter with the search box, for example
`tags.profile = 'local' and tags.source = 'watch'` or
`tags.server_sha = 'abc1234'`; **Group by** a tag compares commits or
models.

### Older calls from a log

`watchtalk-import-sessions` turns the sessions of a saved server log into runs
with their original times:

```sh
uv run watchtalk-import-sessions --platform watchOS --dry-run --fill-replies server.log
uv run watchtalk-import-sessions --platform watchOS --fill-replies server.log
```

- A session that is already a run is skipped, so it can be run again.
  `--fill-replies` adds the reply times to runs from before they were logged.
- The log does not name the commit or the models: `server_sha` is `unknown`
  and the filters show the model as not recorded. Runs are tagged
  `imported = 'true'`.
- It reads the log's times as this Mac's local time, and the MLflow server
  and experiment from `.env` (or `--tracking-uri`, `--experiment`).

### Benchmark

Fixed speech run through the test client, so a drop points to a code or
model change rather than the room. Run it after a server or model change,
against a server with MLflow configured:

```sh
uv run watchtalk-benchmark --list
uv run watchtalk-benchmark --url ws://127.0.0.1:8765/ws --repeat 5
```

| Fixture | Speech |
| --- | --- |
| `quiet-question` | `tests/fixtures/question.wav` |
| `background-voices` | The same question, then two voices talking nearby in short lines with pauses |
| `barge-in` | The question, then the same question 800 ms into the reply |
| `tool-question` | "What time is it right now?" (`current_time` until now answered from the turn's time note, with no tool) |

Each session's run is found by its `session_id` and tagged
`source=benchmark`, `fixture=<name>` and `benchmark=<UTC batch id>`, plus the
client's view (`client_first_audio_ms`, `client_completed`,
`client_violations`). The table it prints comes from those runs, with the
p50 of speech to text, the model's first token, the model to its first
words, text to speech, and tokens per second. To compare models,
change the model in the profile, restart the server, run the benchmark again,
and compare the batches here, on the web app's Benchmark page, or in MLflow
(the `stage/*` metrics). The
fixtures are made with macOS `say` by
`tests/fixtures/benchmark/make_fixtures.py`.

## Web app

SPEC 8.7, 8.9 and 8.11. Call quality by week and by call, the benchmark, the
settings and chat with the agent, on one address. No login; only the tailnet
reaches it:

```text
[browser on tailnet] -> [tailscale serve :8443] -> [watchtalk-server] -> MLflow runs, settings.local.json
```

- Open `https://<host>.<tailnet>.ts.net:8443/` (the `tailscale serve` route
  below), or `http://127.0.0.1:<port>/` on the Mac. `/settings` is the
  settings page. Anyone on the tailnet can open it and change the settings.
- Keep `WATCHTALK_HOST` on loopback. Requests through the Cloudflare Tunnel get
  404, and requests under any other host name get 421.
- Calls and Benchmark need `WATCHTALK_MLFLOW_TRACKING_URI`. While MLflow is down
  they say so; settings and calls work.
- A week is judged only with 20 turns. Targets and flags are in
  `watchtalk_server/targets.py`, from `docs/DEVICE_TESTING.md`.
- `/chat` talks to the profile's agent with its tools, so a
  message can log a meal or change a todo as a call would. Each written
  chat, Watch call and voicemail is a thread, and any of them can be
  continued in writing; "Call me" rings the Watch and goes on with the
  thread by voice. Threads, with what was said on calls and each tool
  call's arguments and results, are kept in `WATCHTALK_CHAT_DB` (default
  `~/.local/state/watchtalk/chat.sqlite3`); delete the file to start over.
  Thread titles and summaries are written by the same model once a thread
  has been quiet for 15 minutes, never during a call.

### Settings

The settings tools read: the todo file, the HealthSync URL and token, the
weather place and preferences, the chore sheet and its ranges, the owner's
time zone, and which of the
profile's tools are on, plus the acknowledgment spoken when a call connects
(on or off, and its phrase) and the call timing. Changes apply from the next
call; no restart. A new phrase is synthesized as soon as it is saved.

- Timing (SPEC 8.7 rule 10), in seconds, empty for the default:
  the end-of-turn wait (how long WatchTalk waits when it thinks you have not
  finished, default 2), the slow-turn line delay (default the profile's
  `tool_cue_after_ms`, 0 off), and the no-transcript timeout (default 3).
  The session summary's `timing` shows what each call used.

- The todo file is any existing `.md` file on this Mac (the one the server
  runs on), entered as an absolute path such as `~/Notes/todo.md`. The todo
  tools edit it in place.
- Values are saved in `settings.local.json` (git-ignored, owner-only); the
  token is never sent to the browser.

### Voice recordings

SPEC 8.10. The settings page's "Voice recordings" panel records the voice
segments of your next N Watch calls (1 to 50), to test telling your voice
apart from other people's. Everyone near the Watch is recorded.

- Each call is a folder in `WATCHTALK_RECORDINGS_DIR` (default
  `~/.local/state/watchtalk/recordings`): one WAV per segment (16 kHz mono) and
  a `manifest.json` with each segment's times, the transcripts, and the
  call's timeline.
- Test client and benchmark calls never record. "Stop" sets the count to 0;
  "Delete all" removes every finished call's folder.

### Build and check

The front end is in `web/` (Node 22, pnpm). The server serves `web/dist`,
which is git-ignored; no Node runs with the server.

```sh
cd web
pnpm install --frozen-lockfile
pnpm check   # types, lint, tests
pnpm build   # writes web/dist
WATCHTALK_WEB_API=http://127.0.0.1:8765 pnpm dev
```

## Install from a release

The launch agent (`local.watchtalk-server`) runs a copy of `server/` from
its plist's `WorkingDirectory`. `bin/watchtalk-service` puts a release, a branch
or a pull request into that copy, restarts the agent, and waits until
`/healthz` reports the version and commit it installed:

```text
[release | --ref | --pr] -> [staged copy + web/dist + commit.json] -rsync--> [agent's copy] -> uv sync -> kickstart -> /healthz
                                                       [agent's copy] -rsync-> [previous]   (for rollback)
```

- `.env`, `settings.local.json` and `.venv` are never copied over. The `.venv`
  keeps its pinned Python, so macOS does not ask again for Documents access;
  the script stops if `uv sync` would replace it.
- The copy it replaces is kept in `previous` next to the agent's copy. When
  the new one does not answer within 300 s (`WATCHTALK_HEALTH_TIMEOUT`), the old
  one goes back and keeps running.
- The agent and its copy are set up once by hand (plist with the profile, port
  and Ollama host; `uv sync --frozen` in the copy). The script reads the copy's
  folder and port from the plist.

Run it from the root of a checkout. `install X.Y.Z` needs `gh` signed in;
`--ref` and `--pr` need `pnpm` and build the web app from that commit.

```sh
server/bin/watchtalk-service install 0.1.0     # a GitHub release
server/bin/watchtalk-service status            # installed and previous version and commit, /healthz
```

An unpacked release tarball installs itself: `bin/watchtalk-service install` from
its folder.

## Upgrade

The same command with the newer version. To test a pull request on the Watch,
install its head, then go back to `main` or a release:

```sh
server/bin/watchtalk-service install 0.2.0
server/bin/watchtalk-service install --pr <number>
server/bin/watchtalk-service install --ref origin/main
```

`--ref` takes any branch, tag or SHA after a fetch of `origin`. A copy built
from a ref is stamped with its commit, so the web app's calls and filters
show which one each call ran on.

## Roll back

```sh
server/bin/watchtalk-service rollback
```

It swaps the agent's copy with `previous`, so a second `rollback` goes forward
again. `.env` and the settings stay as they are. An older copy
reports no version on `/healthz`; the script then waits only for `ok`.

## Releasing

Releases are tagged `server/vX.Y.Z` and follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). They are cut
the same way as the Watch app's ("Releases" in the root
[README.md](../README.md#releases)), or with `/release server`:

1. In a pull request, `python3 scripts/release.py prepare server <patch|minor|major>`
   moves the entries under `## [Unreleased]` in `CHANGELOG.md` to a new
   `## [X.Y.Z] - YYYY-MM-DD` section with its link and raises the version in
   `pyproject.toml` (and `uv.lock`).
2. Merging it makes `.github/workflows/release.yml` tag the merge commit and
   call `.github/workflows/server.yml`, which checks that the tag matches the
   version, runs `ruff check`, `pytest`, `pnpm check` and `pnpm build` on Linux, packs the tarball with `release/pack.sh`, and
   publishes a GitHub Release with that version's changelog section as its
   notes. Pull requests that change the server run the same checks and pack,
   without publishing.

The tarball is `git archive` of `server/` at the tag, plus `web/dist` and the
`commit.json` stamp. In a clean checkout, `(cd web && pnpm build) &&
release/pack.sh` builds the same tarball locally into `out/`.

### Stamping by hand

`watchtalk-stamp <copy>` writes `commit.json` into a copy of this checkout's
server files and web build; `bin/watchtalk-service` and `release/pack.sh` run it.
It refuses when the copy's code, profiles, prompts or lock file differ from
the checkout, and when the web app is not built or the copy has another build.
`commit.json` holds a hash of the code, so a later copy without a new stamp
shows as `-dirty`.

## Reaching the server from the Watch (SPEC section 9)

Two routes reach the same server on `127.0.0.1:8765`. The target is the
Watch straight to the Cloudflare Tunnel (SPEC section 9.1); the tailnet
route through the paired iPhone (section 9.2) stays available.

```text
tunnel:  [Watch: own Wi-Fi or LTE] -> wt-<label>.<domain> -> [Access token] -> [tunnel "mac"] -> [watchtalk-server :8766]
tailnet: [Watch] -> [paired iPhone + Tailscale] -tailnet-> [tailscale serve :8443] -> [watchtalk-server :8765]
```

| Route | Status |
| --- | --- |
| Cloudflare Tunnel, Watch on any network | Supported; device checks D3/D4 |
| `tailscale serve`, Watch through the paired iPhone on the tailnet | Supported. Server side verified (below); Watch side is device check D2t |
| `ws://localhost:8765/ws` | Simulator development only |

### Cloudflare Tunnel

Create the tunnel, its DNS record, and an Access application with a service
token in your Cloudflare account (dashboard or Terraform). On the Mac the connector runs as a
second launch agent, `local.watchtalk-tunnel`, which `bin/watchtalk-service`
sets up beside the server's: it starts at login and restarts when it exits
. Without it every call through the tunnel fails with HTTP 530.

```text
[local.watchtalk-tunnel: cloudflared] -token file-> [Cloudflare edge] -> [watchtalk-server :8766]
```

```sh
brew install cloudflared
# Once; the token goes through the environment, not argv.
TUNNEL_TOKEN="<tunnel token>" <checkout>/server/bin/watchtalk-service tunnel install
server/bin/watchtalk-service status          # last line: tunnel, with its live connections
server/bin/watchtalk-service tunnel restart  # also tunnel logs, tunnel uninstall
# Watch URL:  wss://<tunnel hostname>/ws
```

- The token is kept in `tunnel-token` beside the agent's copy (owner-only);
  the plist and the process list hold only its path. `tunnel install`
  without `TUNNEL_TOKEN` rewrites the agent with the saved token. The log is
  `tunnel.log` beside the server's.
- `install`, `rollback` and `restart` of the server leave the tunnel running.
- After `brew upgrade cloudflared`, run `tunnel restart`.
- Tunnel `mac` forwards to `localhost:8766`, because the HealthSync server
  holds 8765 on that Mac. Set `WATCHTALK_PORT=8766` in `.env` there.
- Turn off a Mullvad exit node in Tailscale first; with it on, the connector
  cannot reach Cloudflare.
- Cloudflare Access rejects a request without the service token at the edge
  (HTTP 401), so it never reaches the server. The Watch sends the token from
  `Config/Server.local.xcconfig`; the test client sends it from
  `WATCHTALK_ACCESS_CLIENT_ID` and `WATCHTALK_ACCESS_CLIENT_SECRET`
  (`terraform output -raw watchtalk_access_client_id` and
  `watchtalk_access_client_secret`).
- Never commit or paste the hostname label, the tunnel token, or the Access
  secret.

- The tunnel publishes only `/ws`, `/voices` (SPEC 6.12), and `/push/voip`
  (SPEC 6.13). A new path the Watch calls needs an ingress rule there too:
  voicemail (SPEC 6.14) needs `/push/alert`, `/voicemail`, `/voicemails`, and
  `^/calls/[^/]+/missed$` (a regex rule, so `POST /calls` and the web
  app's `/calls/<session_id>` pages stay unpublished).

### Tailnet (`tailscale serve`)

The Mac running the server and the iPhone must be on the same tailnet, with
HTTPS certificates enabled for it. Serve on port 8443:

```sh
tailscale serve --bg --https=8443 http://127.0.0.1:8765
# Watch URL: wss://<machine>.<tailnet>.ts.net:8443/ws
tailscale serve --https=8443 off
```

Verified from a Mac on 2026-10-29: `tailscale serve --https=8443` in front of
the server served `wss://<machine>.<tailnet>.ts.net:8443/ws` with a
certificate that curl and Python's default TLS validation accepted. Through
it, a request without a token or with a wrong token got 401, a valid token
got 101, and the test client completed a conversation with an interruption.
Public DNS (1.1.1.1) returned no record for the tailnet name, so only devices
on the tailnet resolve it. Not verified: anything on the Watch. If D2t shows
the Watch cannot reach the tailnet name through the iPhone, reachability is
revisited.
