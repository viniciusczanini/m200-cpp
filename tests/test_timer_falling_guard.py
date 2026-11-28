"""Check when a guarded TOF consumes its preset across a suspended scan."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from examples.compiler_reliability.tof_falling_guard.build_reference import reference_program
from m200.check import check_source
from m200.il import Machine
from m200.numeric import Number
from m200.project import load_project, write_project
from m200.scalar_numeric import Indeterminate


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/compiler_reliability/tof_falling_guard"
SOURCE = FIXTURE / "falling_guard.cpp"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_timer_options_behavior.smbp"


class TimerFallingGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        folder = TemporaryDirectory(prefix="tof-falling-guard-", dir=output)
        cls.addClassCleanup(folder.cleanup)
        cls.work = Path(folder.name)
        cls.reference = cls.work / "reference.smbp"
        write_project(reference_program(), TEMPLATE, cls.reference)
        cls.frames = json.loads((FIXTURE / "trace.json").read_text())

    def test_skipped_fall_and_inactive_low_keep_observing_q_and_v(self):
        report = check_source(
            SOURCE, self.frames, template=TEMPLATE, reference=self.reference, expect=FIXTURE / "expected.json",
            compare_unoptimized=True, compare_unshared=True,
        )
        self.assertEqual(report["frames"], 10)
        self.assertTrue(report["expected_trace"])
        self.assertTrue(report["generated_smbp_vs_il"])
        self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

        vm = Machine(load_project(self.reference))
        preset = Number("i16", "%TM0.P")
        for scan, frame in enumerate(self.frames, 1):
            vm.step(frame.get("inputs"), frame["dt_ms"], frame.get("timer_event"))
            with self.subTest(scan=scan):
                if scan in (2, 3, 4, 5, 9, 10):
                    self.assertIsInstance(vm.read_number(preset), Indeterminate)
                else:
                    self.assertEqual(vm.read_number(preset), 3)

    def test_missing_preset_recovery_faults_on_real_falling_update_and_saves_replay(self):
        trace = self.work / "no-recovery.json"
        frames = json.loads((FIXTURE / "trace.json").read_text())
        del frames[5]["inputs"]["4"]
        trace.write_text(json.dumps(frames))
        replay = self.work / "replay"
        command = [
            str(ROOT / "m200c"), "check", str(SOURCE), "--template", str(TEMPLATE),
            "--reference", str(self.reference), "--trace", str(trace), "--expect", str(FIXTURE / "expected.json"),
            "--compare-unoptimized", "--compare-unshared", "--save-counterexample", str(replay),
        ]
        broken = subprocess.run(command, capture_output=True, text=True, timeout=30)
        self.assertEqual(broken.returncode, 1, broken.stderr)
        self.assertIn("scan 6 (first-falling-in-after-run): reference SMBP=failed, generated IL=completed",
                      broken.stderr)
        saved = json.loads((replay / "replay.json").read_text())
        self.assertEqual(saved["first_failing_scan"], 6)
        self.assertEqual(saved["frames"], 6)
        routes = saved["scan_observations"]["routes"]
        self.assertEqual(routes["reference SMBP"]["status"], "failed")
        self.assertIn("indeterminate integer result observed before recovery: integer division by zero",
                      routes["reference SMBP"]["diagnostic"])
        self.assertEqual(routes["original C++"]["status"], "completed")
        self.assertEqual(routes["generated SMBP"]["status"], "completed")
        trace.unlink()
        reproduced = subprocess.run([str(ROOT / "m200c"), *saved["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), saved["diagnostic"])
