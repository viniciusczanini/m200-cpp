"""Check pulse expiry and permission arbitration against independent scan expectations."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from examples.compiler_reliability.feedback.pulse_arbitration import (
    boundary_samples,
    minimal_samples,
    oracle,
    write_case,
)
from m200.check import check_source


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "examples/compiler_reliability/feedback/pulse_arbitration.cpp"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_timer_10ms.smbp"


class CompilerTimerArbitrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        folder = TemporaryDirectory(prefix="pulse-arbitration-", dir=output)
        cls.addClassCleanup(folder.cleanup)
        cls.work = Path(folder.name)

    def test_literal_critical_scans_and_boundary_matrix(self):
        samples = minimal_samples()
        self.assertEqual(
            [(row["mask"], row["words"]["70"]) for row in oracle(samples)],
            [(0, 0), (9, 0), (13, 2), (2, 0), (2, 0), (2, 0),
             (0, 0), (9, 0), (9, 0), (0, 0), (0, 0), (9, 0)],
        )
        matrix = list(boundary_samples())
        results = {row["label"]: row for row in oracle(matrix) if row["label"].endswith(": boundary")}
        self.assertEqual(len(results), 384)
        # The internal window can stay on while the permission gate drops.
        self.assertEqual(results["29ms mask00 to 06 RUN: boundary"]["mask"], 14)
        self.assertEqual(results["30ms mask00 to 06 RUN: boundary"]["mask"], 2)
        # Live execution accepts the new edge. The same button level on
        # the first RUN scan is an edge baseline even at the same timer age.
        self.assertEqual(results["30ms mask00 to 03 RUN: boundary"]["mask"], 9)
        self.assertEqual(results["30ms mask00 to 03 STOP/RUN: boundary"]["mask"], 0)
        for name, rows, length in (("literal", samples, 12), ("matrix", matrix, 3264)):
            with self.subTest(case=name):
                folder = self.work / name
                write_case(folder, rows)
                report = check_source(
                    SOURCE, [frame for _, frame in rows], template=TEMPLATE,
                    expect=folder / "expected.json", compare_unoptimized=True, compare_unshared=True,
                )
                self.assertEqual(report["frames"], length)
                self.assertTrue(report["expected_trace"])
                self.assertTrue(report["generated_smbp_vs_il"])
                self.assertTrue(report["frontend_optimization_comparison"])
                self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

    def test_unsafe_feedback_overrides_ack_at_deadline_in_portable_replay(self):
        work = self.work / "priority-mutation"
        write_case(work, minimal_samples())
        code = SOURCE.read_text()
        self.assertEqual(code.count("else if (acknowledge"), 1)
        source = work / "wrong_priority.cpp"
        source.write_text(code.replace("else if (acknowledge", "if (acknowledge"))
        replay = work / "replay"
        command = [
            str(ROOT / "m200c"), "check", str(source), "--template", str(TEMPLATE),
            "--trace", str(work / "trace.json"), "--expect", str(work / "expected.json"),
            "--compare-unoptimized", "--compare-unshared", "--save-counterexample", str(replay),
        ]
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("scan 4 (unsafe-feedback-and-ack-at-expiry) %Q0.1", result.stderr)
        saved = json.loads((replay / "replay.json").read_text())
        self.assertEqual(saved["first_failing_scan"], 4)
        self.assertEqual(saved["frames"], 4)
        source.unlink()
        for name in ("trace", "expected"):
            (work / f"{name}.json").unlink()
        reproduced = subprocess.run([str(ROOT / "m200c"), *saved["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), saved["diagnostic"])
