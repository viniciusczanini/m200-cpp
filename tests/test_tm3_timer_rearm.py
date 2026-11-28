"""Observe the expansion image at an exact timer/fault tie on RUN."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from examples.compiler_reliability.tm3_timer_rearm.boundary import case, matrix, write_case

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/compiler_reliability/tm3_timer_rearm"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_tm3dq16t.smbp"


class Tm3TimerRearmTests(unittest.TestCase):
    def test_fault_at_run_deadline_prevents_single_scan_expansion_pulse(self):
        source = FIXTURE / "timer_rearm.cpp"
        expected = FIXTURE / "expected.json"
        cli = str(ROOT / "m200c")
        options = [
            "--template", str(TEMPLATE), "--trace", str(FIXTURE / "trace.json"),
            "--expect", str(expected), "--compare-unoptimized", "--compare-unshared",
        ]
        correct = subprocess.run([cli, "check", str(source), *options],
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(correct.returncode, 0, correct.stderr)
        report = json.loads(correct.stdout)
        self.assertEqual(report["frames"], 15)
        self.assertTrue(report["generated_smbp_vs_il"])
        self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-timer-rearm-", dir=output) as directory:
            folder = Path(directory)
            mutant = folder / "missing-fault-gate.cpp"
            code = source.read_text()
            self.assertEqual(code.count("if (ready && !blocked)"), 1)
            mutant.write_text(code.replace("if (ready && !blocked)", "if (ready)"))
            mutant_rows = json.loads(expected.read_text())
            mutant_rows[4]["mask"] |= 0x80010000
            mutant_expected = folder / "one-scan-pulse.json"
            mutant_expected.write_text(json.dumps(mutant_rows))
            mutant_options = options.copy()
            mutant_options[mutant_options.index("--expect") + 1] = str(mutant_expected)
            pulse = subprocess.run([cli, "check", str(mutant), *mutant_options],
                                   capture_output=True, text=True, timeout=30)
            self.assertEqual(pulse.returncode, 0, pulse.stderr)
            replay = folder / "replay"
            bad = subprocess.run([cli, "check", str(mutant), *options, "--save-counterexample", str(replay)],
                                 capture_output=True, text=True, timeout=30)
            self.assertEqual(bad.returncode, 1, bad.stderr)
            self.assertIn("scan 5 (fault-and-ready-tie-on-run) %Q1.0", bad.stderr)
            saved = json.loads((replay / "replay.json").read_text())
            self.assertEqual(saved["first_failing_scan"], 5)
            self.assertEqual(saved["frames"], 5)
            routes = saved["scan_observations"]["routes"]
            observed = routes["original C++"]
            self.assertTrue(observed["outputs"]["%Q0.0"]["raw"])
            self.assertTrue(observed["outputs"]["%Q0.15"]["raw"])
            self.assertTrue(observed["outputs"]["%Q1.0"]["raw"])
            self.assertTrue(observed["outputs"]["%Q1.15"]["raw"])
            self.assertEqual(observed["words"]["%MW70"]["signed"], 3)
            mutant.unlink()
            repeated = subprocess.run([cli, *saved["argv"]], cwd=replay,
                                      capture_output=True, text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), saved["diagnostic"])

    def test_boundary_matrix_and_fresh_start_before_timer_reset(self):
        source = FIXTURE / "timer_rearm.cpp"
        cli = str(ROOT / "m200c")
        common = [
            "--template", str(TEMPLATE), "--compare-unoptimized", "--compare-unshared",
        ]
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-timer-boundary-", dir=output) as directory:
            folder = Path(directory)
            minimal = folder / "new-edge-before-reset"
            write_case(minimal, case(31, 0, 1, False))
            sweep = folder / "matrix"
            samples = list(matrix())
            self.assertEqual(sum(label.endswith(("running boundary", "resume boundary")) for label, _ in samples), 192)
            write_case(sweep, samples)
            for path, scans in ((minimal, 8), (sweep, 1632)):
                with self.subTest(scans=scans):
                    result = subprocess.run([
                        cli, "check", str(source), *common, "--trace", str(path / "trace.json"),
                        "--expect", str(path / "expected.json"),
                    ], capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout)["frames"], scans)

            mutant = folder / "reuse-completed-qualifier.cpp"
            code = source.read_text()
            self.assertEqual(code.count(" && !qualify.done()"), 1)
            mutant.write_text(code.replace(" && !qualify.done()", ""))
            old_pass = subprocess.run([
                cli, "check", str(mutant), *common, "--trace", str(FIXTURE / "trace.json"),
                "--expect", str(FIXTURE / "expected.json"),
            ], capture_output=True, text=True, timeout=30)
            self.assertEqual(old_pass.returncode, 0, old_pass.stderr)

            replay = folder / "replay"
            failed = subprocess.run([
                cli, "check", str(mutant), *common, "--trace", str(minimal / "trace.json"),
                "--expect", str(minimal / "expected.json"), "--save-counterexample", str(replay),
            ], capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 6 (31ms 000->001 running boundary) %Q0.15", failed.stderr)
            saved = json.loads((replay / "replay.json").read_text())
            self.assertEqual(saved["first_failing_scan"], 6)
            self.assertEqual(saved["frames"], 6)
            outputs = saved["scan_observations"]["routes"]["original C++"]["outputs"]
            self.assertTrue(outputs["%Q1.0"]["raw"])
            self.assertTrue(outputs["%Q1.15"]["raw"])
            mutant.unlink()
            for filename in ("trace.json", "expected.json"):
                (minimal / filename).unlink()
            reproduced = subprocess.run([cli, *saved["argv"]], cwd=replay,
                                        capture_output=True, text=True, timeout=30)
            self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
            self.assertEqual(reproduced.stderr.strip(), saved["diagnostic"])
