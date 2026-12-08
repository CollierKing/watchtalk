#!/usr/bin/env python3
"""Screenshots and video of a watch app in the watchOS Simulator.

    [up: boot + build + install + launch] -> [agent drives via Xcode MCP] -> [shot / roll ... cut] -> build/recordings/<run>/

The agent drives the Simulator with Xcode's device tools (taps, swipes, the
Digital Crown); this script does the rest: picks and boots a Simulator the
tools accept, builds and launches the app, saves full-resolution stills,
records takes with `simctl io recordVideo`, and logs the driving steps of
each take so it can be shot again. The `/watch-capture` skill
(.claude/skills/watch-capture) is the interface.

    scripts/watch_capture.py devices
    scripts/watch_capture.py up <app> [--run SLUG] [--device NAME|UDID] [--no-build] [--headless]
    scripts/watch_capture.py shot <name>
    scripts/watch_capture.py roll <name>
    scripts/watch_capture.py cut
    scripts/watch_capture.py step "<interaction command>" [--target "<element>"] [--note TEXT]
    scripts/watch_capture.py steps [<take>]
    scripts/watch_capture.py status
    scripts/watch_capture.py wrap [--keep-sim]

Standard library only; runs on macOS's /usr/bin/python3 (3.9).
"""

import argparse
import datetime
import json
import os
import plistlib
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
RECORDINGS = ROOT / "build" / "recordings"
DERIVED_DATA = ROOT / "build" / "watch-capture" / "DerivedData"
STATE = RECORDINGS / "current.json"

# Xcode's device tools only accept Simulators of the watchOS that matches the
# installed Xcode (27.x with Xcode 27); older runtimes are refused.
MIN_WATCHOS = (27, 0)

# MARK: - Apps


@dataclass(frozen=True)
class WatchApp:
    name: str
    project: str  # repository-relative .xcodeproj
    scheme: str
    product: str  # .app name under Debug-watchsimulator


APPS: Dict[str, WatchApp] = {
    "watchtalk": WatchApp("watchtalk", "WatchTalk.xcodeproj", "WatchTalk", "WatchTalk.app"),
}

# MARK: - Devices


@dataclass(frozen=True)
class Device:
    udid: str
    name: str
    runtime: str  # e.g. "watchOS 27.2"
    state: str

    @property
    def version(self) -> tuple:
        match = re.search(r"(\d+)(?:\.(\d+))?", self.runtime)
        if not match:
            return (0, 0)
        return (int(match.group(1)), int(match.group(2) or 0))


def parse_devices(simctl_json: dict) -> List[Device]:
    """Available watchOS Simulators from `simctl list devices available --json`."""
    devices = []
    for runtime_id, entries in simctl_json.get("devices", {}).items():
        match = re.search(r"SimRuntime\.watchOS-(\d+)-(\d+)", runtime_id)
        if not match:
            continue
        runtime = f"watchOS {match.group(1)}.{match.group(2)}"
        for entry in entries:
            if entry.get("isAvailable", True):
                devices.append(Device(entry["udid"], entry["name"], runtime, entry.get("state", "")))
    return devices


def size_mm(device: Device) -> int:
    match = re.search(r"\((\d+)mm\)", device.name)
    return int(match.group(1)) if match else 0


def choose_device(devices: List[Device], wanted: Optional[str] = None) -> Device:
    """The Simulator to use: `wanted` (UDID or name) or the best eligible one.

    Best: newest eligible watchOS, an Apple Watch Series before SE or Ultra
    (it is the common shape), then the larger case.
    """
    eligible = [d for d in devices if d.version >= MIN_WATCHOS]
    if wanted:
        for device in devices:
            if wanted in (device.udid, device.name):
                if device.version < MIN_WATCHOS:
                    raise SystemExit(f"{device.name} runs {device.runtime}; Xcode's device tools need watchOS "
                                     f"{MIN_WATCHOS[0]}+. Pick one of: {names(eligible)}")
                return device
        raise SystemExit(f"No available watch Simulator named {wanted!r}. Eligible: {names(eligible)}")
    if not eligible:
        raise SystemExit(f"No watchOS {MIN_WATCHOS[0]}+ Simulator is installed. "
                         "Add one in Xcode > Settings > Components.")
    return max(eligible, key=lambda d: (d.version, "Series" in d.name, size_mm(d)))


def names(devices: List[Device]) -> str:
    return ", ".join(f"{d.name} ({d.runtime})" for d in devices) or "none"


def list_devices() -> List[Device]:
    out = run(["xcrun", "simctl", "list", "devices", "available", "--json"], capture=True)
    return parse_devices(json.loads(out))

# MARK: - Runs and files


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:48].strip("-") or "capture"


def run_dir_for(slug: str, today: Optional[datetime.date] = None, root: Path = RECORDINGS) -> Path:
    """build/recordings/<date>-<slug>, with -2, -3 ... when it already exists."""
    base = f"{(today or datetime.date.today()).isoformat()}-{slugify(slug)}"
    candidate, n = root / base, 2
    while candidate.exists():
        candidate, n = root / f"{base}-{n}", n + 1
    return candidate


def next_file(state: dict, name: str, ext: str) -> Path:
    """NN-<name>.<ext> in the run folder; stills and takes share one counter so the order reads as shot."""
    state["counter"] = state.get("counter", 0) + 1
    return Path(state["run_dir"]) / f"{state['counter']:02d}-{slugify(name)}.{ext}"


def load_state(path: Path = STATE) -> dict:
    if not path.exists():
        raise SystemExit("No capture is running. Start one with: scripts/watch_capture.py up <app>")
    return json.loads(path.read_text())


def save_state(state: dict, path: Path = STATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2) + "\n")


def log_step(state: dict, command: str, target: Optional[str], note: Optional[str]) -> dict:
    """Append one driving step to steps.jsonl; it belongs to the take that is rolling, if any."""
    take = state.get("take") or {}
    entry = {
        "n": state.get("steps", 0) + 1,
        "take": take.get("name"),
        "command": command,
        "target": target,
        "note": note,
        "time": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    state["steps"] = entry["n"]
    with open(Path(state["run_dir"]) / "steps.jsonl", "a") as handle:
        handle.write(json.dumps(entry) + "\n")
    return entry


def read_steps(run_dir: Path, take: Optional[str] = None) -> List[dict]:
    path = run_dir / "steps.jsonl"
    if not path.exists():
        return []
    steps = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [s for s in steps if take is None or s.get("take") == take]

# MARK: - Processes


def run(cmd: List[str], capture: bool = False) -> str:
    """Run a command; with capture, return stdout and keep simctl's chatter (stderr) for failures only."""
    pipe = subprocess.PIPE if capture else None
    result = subprocess.run(cmd, text=True, stdout=pipe, stderr=pipe)
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        raise SystemExit(f"Failed ({result.returncode}): {' '.join(cmd)}" + (f"\n{detail}" if detail else ""))
    return result.stdout or ""


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_for(predicate, timeout: float, interval: float = 0.2) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()

# MARK: - Commands


def cmd_devices(_args) -> None:
    devices = list_devices()
    best = choose_device(devices) if any(d.version >= MIN_WATCHOS for d in devices) else None
    for d in sorted(devices, key=lambda d: (d.version, d.name), reverse=True):
        ok = "eligible" if d.version >= MIN_WATCHOS else "too old for Xcode's device tools"
        mark = "*" if best and d.udid == best.udid else " "
        print(f"{mark} {d.name:32} {d.runtime:12} {d.udid}  {d.state}, {ok}")


def cmd_up(args) -> None:
    if STATE.exists():
        state = json.loads(STATE.read_text())
        if state.get("take") and alive(state["take"]["pid"]):
            raise SystemExit(f"Take {state['take']['name']!r} is still rolling. Run `cut` or `wrap` first.")
    app = APPS.get(args.app)
    if not app:
        raise SystemExit(f"Unknown app {args.app!r}. Known: {', '.join(APPS)}")
    device = choose_device(list_devices(), args.device)

    if device.state != "Booted":
        run(["xcrun", "simctl", "boot", device.udid])
    run(["xcrun", "simctl", "bootstatus", device.udid, "-b"], capture=True)
    if not args.headless:
        run(["open", "-a", "Simulator", "--args", "-CurrentDeviceUDID", device.udid])

    product = DERIVED_DATA / "Build" / "Products" / "Debug-watchsimulator" / app.product
    if not args.no_build:
        print(f"Building {app.scheme} for {device.name} ...", flush=True)
        run(["xcodebuild", "-project", str(ROOT / app.project), "-scheme", app.scheme,
             "-configuration", "Debug", "-destination", f"id={device.udid}",
             "-derivedDataPath", str(DERIVED_DATA), "-quiet", "build"])
    if not product.exists():
        raise SystemExit(f"No build at {product}; run without --no-build.")
    with open(product / "Info.plist", "rb") as handle:
        bundle_id = plistlib.load(handle)["CFBundleIdentifier"]
    run(["xcrun", "simctl", "install", device.udid, str(product)])
    run(["xcrun", "simctl", "launch", "--terminate-running-process", device.udid, bundle_id], capture=True)

    run_dir = run_dir_for(args.run or app.name)
    run_dir.mkdir(parents=True)
    state = {
        "app": app.name,
        "bundle_id": bundle_id,
        "udid": device.udid,
        "device": f"{device.name} ({device.runtime})",
        "run_dir": str(run_dir),
        "counter": 0,
        "steps": 0,
        "take": None,
        "files": [],
    }
    save_state(state)
    print(json.dumps({k: state[k] for k in ("app", "bundle_id", "udid", "device", "run_dir")}, indent=2))


def cmd_shot(args) -> None:
    state = load_state()
    path = next_file(state, args.name, "png")
    run(["xcrun", "simctl", "io", state["udid"], "screenshot", "--type=png", str(path)], capture=True)
    state["files"].append(path.name)
    save_state(state)
    print(path)


def cmd_roll(args) -> None:
    state = load_state()
    if state.get("take") and alive(state["take"]["pid"]):
        raise SystemExit(f"Take {state['take']['name']!r} is already rolling. Run `cut` first.")
    path = next_file(state, args.name, "mov")
    log = path.with_suffix(".log")
    with open(log, "w") as handle:
        proc = subprocess.Popen(
            ["xcrun", "simctl", "io", state["udid"], "recordVideo", "--codec=h264", "--force", str(path)],
            stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
    if not wait_for(lambda: "Recording started" in log.read_text() or proc.poll() is not None, 15):
        proc.send_signal(signal.SIGINT)
        raise SystemExit(f"Recording did not start; see {log}")
    if proc.poll() is not None:
        raise SystemExit(f"Recorder exited ({proc.returncode}); see {log}")
    state["take"] = {"name": slugify(args.name), "pid": proc.pid, "file": str(path), "log": str(log),
                     "started": time.time()}
    save_state(state)
    print(f"rolling {path}")


def stop_take(state: dict) -> Optional[Path]:
    take = state.get("take")
    if not take:
        return None
    path, log = Path(take["file"]), Path(take["log"])
    if alive(take["pid"]):
        try:
            os.killpg(take["pid"], signal.SIGINT)
        except ProcessLookupError:
            pass
        # SIGINT lets simctl finish writing the file; a killed recorder leaves an unplayable one.
        if not wait_for(lambda: not alive(take["pid"]), 30):
            raise SystemExit(f"Recorder {take['pid']} did not stop; see {log}")
    wait_for(lambda: "Wrote video" in log.read_text(), 10)
    state["take"] = None
    if not path.exists() or path.stat().st_size == 0:
        save_state(state)
        raise SystemExit(f"Take {take['name']!r} produced no video; see {log}")
    if "Wrote video" in log.read_text():
        log.unlink()
    state["files"].append(path.name)
    save_state(state)
    seconds = time.time() - take["started"]
    print(f"cut {path} ({seconds:.0f} s)")
    return path


def cmd_cut(_args) -> None:
    state = load_state()
    if not stop_take(state):
        raise SystemExit("Nothing is rolling.")


def cmd_step(args) -> None:
    state = load_state()
    entry = log_step(state, args.command, args.target, args.note)
    save_state(state)
    print(f"step {entry['n']}" + (f" in take {entry['take']}" if entry["take"] else ""))


def cmd_steps(args) -> None:
    state = load_state()
    for step in read_steps(Path(state["run_dir"]), args.take):
        target = f"  ({step['target']})" if step.get("target") else ""
        print(f"{step['n']:3} {step.get('take') or '-':16} {step['command']}{target}")


def cmd_status(_args) -> None:
    state = load_state()
    take = state.get("take")
    rolling = take and alive(take["pid"])
    print(f"app      {state['app']} ({state['bundle_id']})")
    print(f"device   {state['device']} {state['udid']}")
    print(f"run      {state['run_dir']}")
    print(f"rolling  {take['name'] + ' -> ' + take['file'] if rolling else 'no'}")
    print(f"files    {len(state['files'])}, steps {state.get('steps', 0)}")


def cmd_wrap(args) -> None:
    state = load_state()
    stop_take(state)
    run_dir = Path(state["run_dir"])
    lines = [f"# {run_dir.name}", "", f"- App: {state['app']} ({state['bundle_id']})",
             f"- Device: {state['device']}", ""]
    files = sorted(state["files"])  # NN- prefix: the order they were shot
    lines += [f"- {name}" for name in files]
    (run_dir / "README.md").write_text("\n".join(lines) + "\n")
    if not args.keep_sim:
        subprocess.run(["xcrun", "simctl", "shutdown", state["udid"]], stderr=subprocess.DEVNULL)
    STATE.unlink()
    print(run_dir)
    for name in files:
        print(f"  {name}")

# MARK: - Main


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("devices", help="list watch Simulators; * marks the default").set_defaults(func=cmd_devices)

    up = sub.add_parser("up", help="boot, build, install and launch; start a run folder")
    up.add_argument("app", choices=sorted(APPS))
    up.add_argument("--run", help="run name (default: the app)")
    up.add_argument("--device", help="Simulator name or UDID (default: newest eligible Series)")
    up.add_argument("--no-build", action="store_true", help="install the last build")
    up.add_argument("--headless", action="store_true", help="do not open the Simulator window")
    up.set_defaults(func=cmd_up)

    shot = sub.add_parser("shot", help="save a full-resolution still")
    shot.add_argument("name")
    shot.set_defaults(func=cmd_shot)

    roll = sub.add_parser("roll", help="start recording a take")
    roll.add_argument("name")
    roll.set_defaults(func=cmd_roll)

    sub.add_parser("cut", help="stop the take and finish its file").set_defaults(func=cmd_cut)

    step = sub.add_parser("step", help="log a driving step (for retakes)")
    step.add_argument("command", help="the Xcode interaction command that was sent, e.g. 't 120 140'")
    step.add_argument("--target", help="the element it hit, as the hierarchy names it")
    step.add_argument("--note")
    step.set_defaults(func=cmd_step)

    steps = sub.add_parser("steps", help="print logged steps, of one take or all")
    steps.add_argument("take", nargs="?")
    steps.set_defaults(func=cmd_steps)

    sub.add_parser("status", help="show the current run").set_defaults(func=cmd_status)

    wrap = sub.add_parser("wrap", help="cut, index the run, shut the Simulator down")
    wrap.add_argument("--keep-sim", action="store_true")
    wrap.set_defaults(func=cmd_wrap)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
