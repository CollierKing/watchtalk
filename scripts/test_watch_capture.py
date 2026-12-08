"""Tests for scripts/watch_capture.py. Run: python3 -m unittest discover -s scripts -p 'test_*.py'"""

import datetime
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_capture as wc  # noqa: E402

SIMCTL = {
    "devices": {
        "com.apple.CoreSimulator.SimRuntime.watchOS-26-5": [
            {"udid": "OLD-46", "name": "Apple Watch Series 11 (46mm)", "state": "Shutdown", "isAvailable": True},
        ],
        "com.apple.CoreSimulator.SimRuntime.watchOS-27-2": [
            {"udid": "S12-42", "name": "Apple Watch Series 12 (42mm)", "state": "Shutdown", "isAvailable": True},
            {"udid": "S12-46", "name": "Apple Watch Series 12 (46mm)", "state": "Booted", "isAvailable": True},
            {"udid": "U4-49", "name": "Apple Watch Ultra 4 (49mm)", "state": "Shutdown", "isAvailable": True},
            {"udid": "GONE", "name": "Apple Watch SE 3 (44mm)", "state": "Shutdown", "isAvailable": False},
        ],
        "com.apple.CoreSimulator.SimRuntime.iOS-27-2": [
            {"udid": "PHONE", "name": "iPhone 18 Pro", "state": "Shutdown", "isAvailable": True},
        ],
    }
}


# MARK: - Devices


class DeviceTests(unittest.TestCase):
    def setUp(self):
        self.devices = wc.parse_devices(SIMCTL)

    def test_parses_only_available_watch_simulators(self):
        self.assertEqual(sorted(d.udid for d in self.devices), ["OLD-46", "S12-42", "S12-46", "U4-49"])
        self.assertEqual(next(d for d in self.devices if d.udid == "S12-46").runtime, "watchOS 27.2")

    def test_default_is_newest_eligible_series_largest_case(self):
        self.assertEqual(wc.choose_device(self.devices).udid, "S12-46")

    def test_wanted_by_name_or_udid(self):
        self.assertEqual(wc.choose_device(self.devices, "Apple Watch Ultra 4 (49mm)").udid, "U4-49")
        self.assertEqual(wc.choose_device(self.devices, "S12-42").udid, "S12-42")

    def test_refuses_runtime_the_device_tools_reject(self):
        with self.assertRaises(SystemExit) as caught:
            wc.choose_device(self.devices, "OLD-46")
        self.assertIn("watchOS 27+", str(caught.exception))

    def test_unknown_device(self):
        with self.assertRaises(SystemExit):
            wc.choose_device(self.devices, "Apple Watch Series 99")

    def test_no_eligible_device(self):
        old_only = [d for d in self.devices if d.udid == "OLD-46"]
        with self.assertRaises(SystemExit):
            wc.choose_device(old_only)


# MARK: - Runs and files


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_slugify(self):
        self.assertEqual(wc.slugify("Start a call, then Settings!"), "start-a-call-then-settings")
        self.assertEqual(wc.slugify("!!!"), "capture")

    def test_run_dir_gets_suffix_when_taken(self):
        day = datetime.date(2026, 12, 2)
        first = wc.run_dir_for("WatchTalk demo", day, self.root)
        self.assertEqual(first.name, "2026-12-02-watchtalk-demo")
        first.mkdir()
        self.assertEqual(wc.run_dir_for("WatchTalk demo", day, self.root).name, "2026-12-02-watchtalk-demo-2")

    def test_stills_and_takes_share_one_counter(self):
        state = {"run_dir": str(self.root), "counter": 0}
        self.assertEqual(wc.next_file(state, "Home screen", "png").name, "01-home-screen.png")
        self.assertEqual(wc.next_file(state, "start call", "mov").name, "02-start-call.mov")

    def test_steps_belong_to_the_rolling_take(self):
        state = {"run_dir": str(self.root), "steps": 0, "take": None}
        wc.log_step(state, "b c", None, "explore")
        state["take"] = {"name": "start-call"}
        wc.log_step(state, "t 208 274", "Button 'Start'", None)
        wc.log_step(state, "c 0.5", None, None)
        self.assertEqual(state["steps"], 3)
        take = wc.read_steps(self.root, "start-call")
        self.assertEqual([s["command"] for s in take], ["t 208 274", "c 0.5"])
        self.assertEqual(take[0]["target"], "Button 'Start'")
        self.assertEqual(len(wc.read_steps(self.root)), 3)

    def test_state_round_trip_and_missing_state(self):
        path = self.root / "current.json"
        with self.assertRaises(SystemExit):
            wc.load_state(path)
        wc.save_state({"run_dir": "x", "files": ["01-a.png"]}, path)
        self.assertEqual(json.loads(path.read_text())["files"], ["01-a.png"])
        self.assertEqual(wc.load_state(path)["run_dir"], "x")


if __name__ == "__main__":
    unittest.main()
