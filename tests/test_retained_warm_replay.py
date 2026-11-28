"""Replay the explicit retained-image power return in the checker and simulator."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from m200.model import Program


ROOT = Path(__file__).resolve().parents[1]
CLI = str(ROOT / "m200c")
FIXTURE = ROOT / "examples/compiler_reliability/modbus_replay"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_modbus_bare_abort_read.smbp"


class RetainedWarmReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        folder = TemporaryDirectory(prefix="retained-warm-replay-", dir=output)
        cls.addClassCleanup(folder.cleanup)
        cls.work = Path(folder.name)

    def run_cli(self, arguments, **options):
        return subprocess.run([CLI, *map(str, arguments)], capture_output=True,
                              text=True, timeout=30, **options)

    def test_retained_return_wins_at_modbus_deadline_without_advancing_the_clock(self):
        source = FIXTURE / "retained_poller.cpp"
        options = [
            "--template", TEMPLATE, "--trace", FIXTURE / "retained_trace.json",
            "--expect", FIXTURE / "retained_expected.json", "--modbus-script", FIXTURE / "retained_modbus.json",
            "--compare-unoptimized", "--compare-unshared",
        ]
        report = self.run_cli(["check", source, *options])
        self.assertEqual(report.returncode, 0, report.stderr)
        result = json.loads(report.stdout)
        self.assertEqual(result["frames"], 18)
        self.assertEqual(result["modbus_replay"], {"transactions": 3, "ignored_replies": 2})
        self.assertTrue(result["expected_trace"])
        self.assertTrue(result["temporary_allocation_comparison"]["smbp_checked"])

        mutant = self.work / "held-ack-priority.cpp"
        text = source.read_text()
        self.assertEqual(text.count("if (warm)"), 1)
        mutant.write_text(text.replace("if (warm)", "if (warm && !plc::input(1))"))
        replay = self.work / "held-ack-priority-replay"
        failed = self.run_cli(["check", mutant, *options, "--save-counterexample", replay])
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn("scan 10 (retained-return-overrides-held-ack)", failed.stderr)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["first_failing_scan"], 10)
        self.assertEqual(record["frames"], 18)
        mutant.unlink()
        repeated = self.run_cli(record["argv"], cwd=replay)
        self.assertEqual(repeated.returncode, 1, repeated.stderr)
        self.assertEqual(repeated.stderr.strip(), record["diagnostic"])

    def test_earlier_failure_keeps_the_first_retained_return_in_the_replay(self):
        source, trace, expected = (self.work / name for name in ("early.cpp", "early-trace.json", "early-expect.json"))
        source.write_text("#include <plc.hpp>\nvoid scan(){plc::output(0,plc::system(1));}\n")
        trace.write_text(json.dumps([
            {}, {"timer_event": "power_off"}, {"timer_event": "retained_power_return"}, {},
        ]))
        expected.write_text(json.dumps([{"mask": value} for value in (1, 0, 1, 0)]))
        replay = self.work / "before-model-event"
        failed = self.run_cli(["check", source, "--trace", trace, "--expect", expected,
                               "--save-counterexample", replay])
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn("scan 1 %Q0.0: expected trace=True, original C++=False", failed.stderr)
        saved = json.loads((replay / "replay.json").read_text())
        self.assertEqual(saved["first_failing_scan"], 1)
        self.assertEqual(saved["frames"], 3)
        for path in (source, trace, expected):
            path.unlink()
        rerun = self.run_cli(saved["argv"], cwd=replay)
        self.assertEqual(rerun.returncode, 1, rerun.stderr)
        self.assertEqual(rerun.stderr.strip(), saved["diagnostic"])

    def test_simulate_distinguishes_retained_return_from_timer_only_restart(self):
        program = self.work / "warm-flags.m200.json"
        program.write_text(json.dumps(Program([
            ["LD %S1", "ST %Q0.0"], ["LD %S13", "ST %Q0.1"],
        ]).as_dict()))
        trace = self.work / "warm-flags.json"
        trace.write_text(json.dumps([
            {"dt_ms": 0}, {"dt_ms": 0, "timer_event": "power_off"},
            {"dt_ms": 0, "timer_event": "retained_power_return"}, {"dt_ms": 0},
            {"dt_ms": 0, "timer_event": "power_off"},
            {"dt_ms": 0, "timer_event": "warm_restart"}, {"dt_ms": 0},
        ]))
        report = self.run_cli(["simulate", program, "--trace", trace])
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertEqual([row[:2] for row in json.loads(report.stdout)],
                         [[False, True], [False, True], [True, False], [False, False],
                          [False, False], [False, False], [False, False]])

        trace.write_text(json.dumps([{"timer_event": "retained_power_return"}]))
        invalid = self.run_cli(["simulate", program, "--trace", trace])
        self.assertEqual(invalid.returncode, 1, invalid.stderr)
        self.assertIn("retained power return requires power_off", invalid.stderr)
