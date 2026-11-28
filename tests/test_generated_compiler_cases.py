"""Check the generated compiler audit and its first-divergence report."""

import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tests/stress/compiler_differential.py"
OUTPUT = ROOT / "output"


class GeneratedCompilerCasesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        OUTPUT.mkdir(exist_ok=True)

    def test_dropped_observation_is_reported_at_its_scan(self):
        from tests.stress.compiler_differential import first_difference

        row = ([False] * 16, [0])
        failure = first_difference("generated SMBP", [row, row], [row], (20,))
        self.assertEqual(failure, {
            "stage": "generated SMBP", "scan": 2, "error": "missing observation",
        })

    def test_seeded_cases_match_independent_observations_in_all_routes(self):
        with tempfile.TemporaryDirectory(dir=OUTPUT) as directory:
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--seed", "98", "--cases", "2",
                 "--scans", "12", "--output", directory],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            report = json.loads(result.stdout)
            self.assertEqual(report["scans"], 24)
            self.assertEqual(report["seed"], 98)
            self.assertEqual(set(report["routes"]), {
                "cpp_sdk", "optimized_ir", "optimized_smbp",
                "unoptimized_ir", "unoptimized_smbp",
            })
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_mutated_word_write_reports_first_address_and_keeps_failing_prefix(self):
        self.assertTrue(SCRIPT.is_file(), "Generated compiler audit command is missing")
        from tests.stress.compiler_differential import Case, check_case, render_cpp

        case = Case.generate(random.Random(23), 0)
        edge_pin, pair_pin, skip_pin, *_ = case.pins
        frames = [
            {"inputs": {}},
            {"inputs": {str(pair_pin): True, str(skip_pin): True}},
            {"inputs": {str(edge_pin): True}},
        ]
        self.assertFalse(case.pair_after_jump)
        address = case.base + 1
        high = case.pair[1]
        wrong = -2 if high == -1 else high + (-1 if high > 0 else 1)
        original = f"plc::write_word({address}, {high});"
        source = render_cpp(case).replace(original, f"plc::write_word({address}, {wrong});", 1)
        with tempfile.TemporaryDirectory(dir=OUTPUT) as directory:
            result = check_case(case, source, frames, Path(directory), seed=23)
            failure = result["first_difference"]
            self.assertEqual(failure["scan"], 2)
            self.assertEqual(failure["address"], f"%MW{address}")
            self.assertEqual(failure["expected"], high)
            self.assertEqual(failure["actual"], wrong)
            folder = Path(result["artifacts"])
            self.assertEqual(json.loads((folder / "trace.json").read_text()), frames[:2])
            expected = json.loads((folder / "expected.json").read_text())
            self.assertEqual(len(expected), 2)
            self.assertEqual(expected[1][f"%MW{address}"], high)
            self.assertEqual((folder / "case.cpp").read_text(), source)
