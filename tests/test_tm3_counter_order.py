"""Publish the counter's final result when both count commands arrive together."""

import json
from pathlib import Path
from shutil import copyfile
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/compiler_reliability/tm3_counter_order"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_tm3dq16t.smbp"
CLI = str(ROOT / "m200c")


class Tm3CounterOrderTests(unittest.TestCase):
    def test_expansion_ignores_intermediate_preset_on_simultaneous_counts(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-counter-order-", dir=output) as directory:
            folder = Path(directory)
            template = Path(copyfile(TEMPLATE, folder / "template.smbp"))
            source, trace, expected = (
                Path(copyfile(FIXTURE / name, folder / name))
                for name in ("counter_order.cpp", "trace.json", "expected.json")
            )
            options = ["--template", template, "--trace", trace, "--compare-unoptimized", "--compare-unshared"]

            checked = subprocess.run([CLI, "check", source, *options, "--expect", expected],
                                     capture_output=True, text=True, timeout=30)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            report = json.loads(checked.stdout)
            self.assertEqual(report["frames"], 16)
            for check in ("original_cpp_vs_il", "reverse_cpp_vs_il", "generated_smbp_vs_il",
                          "expected_trace", "frontend_optimization_comparison"):
                self.assertTrue(report[check], check)
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            mutant = folder / "intermediate-done-publishes.cpp"
            code = source.read_text()
            guard = "if (done_after_down)"
            self.assertEqual(code.count(guard), 1)
            mutant.write_text(code.replace(guard, "if (done_after_up || done_after_down)"))

            pulse_expected = folder / "one-scan-pulse.json"
            pulse_rows = json.loads(expected.read_text())
            pulse_rows[3]["mask"] |= 0x80010018
            pulse_expected.write_text(json.dumps(pulse_rows))
            pulse = subprocess.run([CLI, "check", mutant, *options, "--expect", pulse_expected],
                                   capture_output=True, text=True, timeout=30)
            self.assertEqual(pulse.returncode, 0, pulse.stderr)

            replay = folder / "replay"
            failed = subprocess.run([CLI, "check", mutant, *options, "--expect", expected,
                                     "--save-counterexample", replay],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 4 (simultaneous-counts-reach-preset-only-after-up) %Q0.3", failed.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 4)
            self.assertEqual(record["frames"], 4)
            routes = record["scan_observations"]["routes"]
            for name in ("original C++", "generated SMBP"):
                with self.subTest(route=name):
                    observed = routes[name]
                    for pin in ("%Q0.0", "%Q0.3", "%Q0.4", "%Q1.0", "%Q1.15"):
                        self.assertTrue(observed["outputs"][pin]["raw"], pin)
                    self.assertFalse(observed["outputs"]["%Q0.1"]["raw"])
                    self.assertFalse(observed["outputs"]["%Q0.2"]["raw"])
                    self.assertEqual(observed["words"]["%MW70"]["signed"], 2)
                    self.assertEqual(observed["words"]["%MW71"]["signed"], 1)

            for original in (source, mutant, template, trace, expected, pulse_expected):
                original.unlink()
            repeated = subprocess.run([CLI, *record["argv"]], cwd=replay, capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), record["diagnostic"])
