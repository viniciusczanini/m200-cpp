"""Check preservation and recovery of a retentive dynamic timer at restart."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from examples.compiler_reliability.retentive_tof.build_reference import reference_program
from m200.check import check_source
from m200.il import Machine
from m200.native import observe_native
from m200.numeric import Number
from m200.project import load_project, write_project
from m200.scalar_numeric import Indeterminate


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/compiler_reliability/retentive_tof"
SOURCE = FIXTURE / "retentive_tof.cpp"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_timer_options_behavior.smbp"


class TimerColdRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        folder = TemporaryDirectory(prefix="retentive-tof-", dir=output)
        cls.addClassCleanup(folder.cleanup)
        cls.work = Path(folder.name)
        cls.reference = cls.work / "reference.smbp"
        write_project(reference_program(), TEMPLATE, cls.reference)
        cls.frames = json.loads((FIXTURE / "trace.json").read_text())
        cls.expected = json.loads((FIXTURE / "expected.json").read_text())

    def test_cold_discards_stale_preset_quality_and_restores_known_value(self):
        native = observe_native(SOURCE, self.frames, watch_words=(70, 71))
        self.assertEqual(len(native), len(self.expected))
        for scan, (want, (outputs, words)) in enumerate(zip(self.expected, native), 1):
            with self.subTest(native_scan=scan):
                self.assertEqual(sum(bit << pin for pin, bit in enumerate(outputs)), want["mask"])
                self.assertEqual(words, [want["words"]["70"], want["words"]["71"]])

        machine = Machine(load_project(self.reference))
        preset = Number("i16", "%TM0.P")
        for frame in self.frames[:14]:
            machine.step(frame.get("inputs"), frame["dt_ms"], frame.get("timer_event"))
        self.assertIsInstance(machine.read_number(preset), Indeterminate)
        self.assertEqual(machine.timers[0].preset, 7)
        report = check_source(
            SOURCE, self.frames, template=TEMPLATE, reference=self.reference, expect=FIXTURE / "expected.json",
            compare_unoptimized=True, compare_unshared=True,
        )
        self.assertEqual(report["frames"], 19)
        self.assertTrue(report["expected_trace"])
        self.assertTrue(report["generated_smbp_vs_il"])
        self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

    def test_warm_instead_of_cold_keeps_preset_indeterminate_in_portable_replay(self):
        altered = self.work / "warm-instead-of-cold.json"
        frames = [dict(frame) for frame in self.frames]
        frames[14]["timer_event"] = "warm_restart"
        altered.write_text(json.dumps(frames))
        replay = self.work / "replay"
        command = [
            str(ROOT / "m200c"), "check", str(SOURCE), "--reference", str(self.reference),
            "--trace", str(altered), "--watch-word", "70",
            "--compare-unoptimized", "--compare-unshared", "--save-counterexample", str(replay),
        ]
        first = subprocess.run(command, capture_output=True, text=True, timeout=30)
        self.assertEqual(first.returncode, 1, first.stderr)
        self.assertIn("at scan 15 %MW70: reference SMBP=indeterminate, original C++=7", first.stderr)
        saved = json.loads((replay / "replay.json").read_text())
        self.assertEqual(saved["first_failing_scan"], 15)
        self.assertEqual(saved["frames"], 15)
        altered.unlink()
        reproduced = subprocess.run([str(ROOT / "m200c"), *saved["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), saved["diagnostic"])
