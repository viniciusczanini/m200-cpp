"""Reject a confirmation that arrives on the permit grace deadline."""

import json
from pathlib import Path
from shutil import copyfile
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/compiler_reliability/tm3_grace_deadline"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_tm3dq16t.smbp"
CLI = str(ROOT / "m200c")


class Tm3GraceDeadlineTests(unittest.TestCase):
    def test_grace_expiry_wins_when_confirmation_becomes_ready_on_run(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-grace-deadline-", dir=output) as directory:
            folder = Path(directory)
            template = Path(copyfile(TEMPLATE, folder / "template.smbp"))
            source, trace, expected = (
                Path(copyfile(FIXTURE / name, folder / name))
                for name in ("grace_deadline.cpp", "trace.json", "expected.json")
            )
            options = [
                "--template", template, "--trace", trace, "--expect", expected,
                "--compare-unoptimized", "--compare-unshared",
            ]

            checked = subprocess.run([CLI, "check", source, *options], capture_output=True,
                                     text=True, timeout=30)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            report = json.loads(checked.stdout)
            self.assertEqual(report["frames"], 19)
            for check in ("original_cpp_vs_il", "reverse_cpp_vs_il", "generated_smbp_vs_il",
                          "expected_trace", "frontend_optimization_comparison"):
                self.assertTrue(report[check], check)
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            # An extra grace tick keeps Q high while V is already three.
            mutant = folder / "extra-grace-tick.cpp"
            code = source.read_text()
            preset = "plc::Tof permit_grace{1, 10, 3};"
            self.assertEqual(code.count(preset), 1)
            mutant.write_text(code.replace(preset, "plc::Tof permit_grace{1, 10, 4};"))

            replay = folder / "replay"
            failed = subprocess.run([CLI, "check", mutant, *options, "--save-counterexample", replay],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 7 (run-at-confirmation-and-grace-expiry) %Q0.0", failed.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 7)
            self.assertEqual(record["frames"], 7)
            routes = record["scan_observations"]["routes"]
            for name in ("original C++", "generated SMBP"):
                with self.subTest(route=name):
                    observed = routes[name]
                    for pin in ("%Q0.0", "%Q0.1", "%Q0.2", "%Q0.3", "%Q0.6", "%Q1.0", "%Q1.15"):
                        self.assertTrue(observed["outputs"][pin]["raw"], pin)
                    for pin in ("%Q0.4", "%Q0.5"):
                        self.assertFalse(observed["outputs"][pin]["raw"], pin)
                    self.assertEqual(observed["words"]["%MW70"]["signed"], 2)
                    self.assertEqual(observed["words"]["%MW71"]["signed"], 3)

            for original in (source, mutant, template, trace, expected):
                original.unlink()
            repeated = subprocess.run([CLI, *record["argv"]], cwd=replay, capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), record["diagnostic"])
