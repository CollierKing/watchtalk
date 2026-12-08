---
name: watch-capture
description: Capture screenshots and video of a watch app (WatchTalk) running in the watchOS Simulator, either interactively with the owner directing ("show me settings", "rolling", "shot", "cut") or from a plain description of the flow to capture. Use when the owner wants watch screenshots, a screen recording or demo clip of a watch app, to explore the watch app through the agent, to retake a recorded sequence, or types /watch-capture.
---

# Watch Capture

The owner directs; you drive the watch Simulator and keep the camera.
`scripts/watch_capture.py` boots, builds, saves stills and records takes;
Xcode's device tools do the taps, swipes and Digital Crown.

```text
owner: "open settings" -> you: Xcode MCP tap -> screenshot back to owner
owner: "rolling" / "shot" / "cut" -> scripts/watch_capture.py roll / shot / cut -> build/recordings/<date>-<run>/
```

Simulator only. A real watch cannot be recorded by an agent: watchOS has no
capture API, and Apple Watch Mirroring (iPhone Settings > Accessibility) has
to be switched on by hand before recording the iPhone screen.

## Start

1. `python3 scripts/watch_capture.py up watchtalk --run "<short name>"`
   picks the newest watchOS 27+ Simulator (Series, largest case), boots it,
   opens the Simulator window, builds and installs the app, launches it and
   creates the run folder. It prints `udid`, `bundle_id` and `run_dir`.
   `--device "<name or UDID>"`, `--no-build` (reuse the last build) and
   `--headless` are optional; `devices` lists the choices.
2. `DeviceInteractionStartSession` with `deviceIdentifier` = the `udid` and
   `sessionIdentifier` = `Watch Capture <run>`. Xcode's device tools only
   accept the watchOS Simulators of the installed Xcode (27.x); `up` already
   picks one.
3. `DeviceInteractionSynthesize` with no command and
   `activationBundleId` = the `bundle_id`, then read the hierarchy file and
   show the owner the screenshot (Read its `screenshotPath`).

Drive the session yourself, not through a subagent: the tool suggests a
subagent for verification, but here the owner reacts to every step.

## Driving commands (`interactionCommand`)

Confirmed on a watchOS 27.2 Simulator. Coordinates are points from the
hierarchy (208 x 248 on a 46 mm watch); stills are 2x pixels, so never take
positions from a saved PNG.

| Command | Does |
| --- | --- |
| `t <x> <y>` | Tap (use the element's `hitPoint`) |
| `t <x1> <y1> f <x2> <y2> 0.3` | Swipe; up = larger y to smaller y |
| `c <turns>` | Rotate the Digital Crown; `1.0` one turn, the sign sets direction |
| `b c` / `b s` | Press the Digital Crown / the side button |
| `w <seconds>` | Wait |

Read the hierarchy before each move and use `hitPoint` values; fall back to
estimating from the screenshot only after a hitPoint tap did nothing. After
a move, the tool returns a new screenshot and hierarchy: check the screen
changed as expected, retry once if not, then report.

After every command you send, log it, so a take can be shot again:

```sh
python3 scripts/watch_capture.py step "<command>" --target "<element as the hierarchy names it>"
```

## Director mode (default)

Explore first: the owner says what to look at, you make the moves, then
show the screenshot and say in one line what is on screen and where they can
go from there. Nothing is saved while exploring except the step log.

| Owner says | You run |
| --- | --- |
| "rolling", "action", "record <name>" | `roll "<name>"`, then wait for direction |
| "shot", "still", "grab that <name>" | `shot "<name>"` |
| "cut" | `cut`; say the file and its length |
| "again", "retake <name>" | Retake (below) |
| "where are we" | `status` |
| "wrap", "that's all" | Wrap (below) |

Name takes and stills after what they show (`start-call`, `settings-voice`);
the script numbers them in shooting order (`01-home.png`, `02-start-call.mov`).
Keep each reply to the screenshot plus one line; the owner is watching the
Simulator window too.

## From a description

When the owner gives the whole flow at once (`/watch-capture watchtalk "open
settings, scroll to Version, still of it, video of the whole thing"`):

1. Write a shot list: one line per still or take with the moves it needs.
   Show it, then run it unless something in it is ambiguous; then ask one
   question.
2. Explore without recording to find the positions, then `roll`, replay the
   moves at a steady pace (`w 0.8` between moves so viewers can follow),
   `shot` at the asked moments, `cut`.
3. Show the stills and say where the video is. Offer nothing else; the owner
   says if a retake is needed.

## Retake

`steps <take>` prints the moves logged during that take. Return the app to
the take's starting screen (`up --no-build` relaunches it), `roll` a new take
with the same name (it gets a new number), and replay each move. Re-read the
hierarchy before each one: if an element moved, tap it by its logged
`target`, not the old coordinates.

## Wrap

1. `python3 scripts/watch_capture.py wrap` cuts any rolling take, writes the
   run folder's `README.md` index and shuts the Simulator down
   (`--keep-sim` keeps it running).
2. `DeviceInteractionEndSession` with the session name.
3. Tell the owner the run folder path and list its files.

Runs stay in `build/recordings/` (git-ignored). Never commit them.

## Good to know

- `simctl` writes video frames only when the screen changes, so a still
  pause in a take comes out shorter than it was live.
- The watchOS Simulator has no status bar override; the clock shows the
  Mac's time.
- WatchTalk's call screens need a server address and token, which only a
  checkout with `Config/Server.local.xcconfig` builds in. Without
  it, Start fails; the home and Settings screens still work. The Simulator
  uses the Mac's microphone.
- Another watch app: add it to `APPS` in `scripts/watch_capture.py`
  (project, scheme, product).
