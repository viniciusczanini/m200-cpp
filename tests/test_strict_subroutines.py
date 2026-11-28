"""Strict PLC validation must follow actual SR call and return paths."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "m200c"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_subroutine_sr0.smbp"

TAKEN_CALL = """#include <plc.hpp>
void leaf() { plc::write_word(20, 2); }
plc::Subroutine fill{0, leaf, "fill divisor", 2};
void scan() {
    plc::write_word(20, 0);
    fill.call(plc::input(0));
    if (plc::input(0)) plc::write_word(21, plc::div_i16(12, plc::read_word(20)));
}
"""

REPEATED_CALL = """#include <plc.hpp>
void leaf() {
    if (plc::read_m(20)) {
        plc::write_word(22, plc::div_i16(12, plc::read_word(20)));
    }
    plc::write_word(20, 0);
    plc::write_m(20, true);
}
plc::Subroutine step{0, leaf, "step twice", 2};
void scan() {
    plc::write_word(20, 2);
    plc::write_m(20, false);
    step.call(plc::input(0));
    step.call(plc::input(0));
}
"""

EARLY_RETURN = """#include <plc.hpp>
void leaf() {
    if (plc::input(1)) return;
    plc::write_word(20, 4);
}
plc::Subroutine fill{0, leaf, "return without writing", 2};
void scan() {
    plc::write_word(20, 0);
    fill.call(plc::input(0));
    if (plc::input(0) && !plc::input(1)) {
        plc::write_word(21, plc::div_i16(12, plc::read_word(20)));
    }
}
"""


class StrictSubroutineTests(unittest.TestCase):
    def setUp(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        temporary = TemporaryDirectory(prefix="strict-subroutines-", dir=output)
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.source = self.folder / "case.cpp"

    def run_cli(self, *arguments):
        return subprocess.run([str(CLI), *map(str, arguments)], capture_output=True, text=True, timeout=30)

    def validate_source(self, text):
        self.source.write_text(text)
        result = self.run_cli("validate", self.source, "--template", TEMPLATE, "--strict")
        self.assertIn(result.returncode, (0, 1), result.stderr)
        self.assertTrue(result.stdout, result.stderr)
        return result, json.loads(result.stdout)

    def assert_safe(self, text):
        result, report = self.validate_source(text)
        self.assertEqual(report["coverage"]["status"], "complete", report)
        self.assertEqual(report["diagnostics"], [])
        self.assertEqual(result.returncode, 0, report)
        self.assertEqual(report["status"], "validation_passed")
        self.assertEqual(report["checks"]["smbp"], "passed")

    def assert_potential_zero(self, text, *, line, subroutine=None):
        result, report = self.validate_source(text)
        self.assertEqual(report["coverage"]["status"], "complete", report)
        self.assertEqual(result.returncode, 1, report)
        self.assertEqual(report["status"], "warnings_rejected")
        finding, = report["diagnostics"]
        self.assertEqual((finding["code"], finding["certainty"]), ("integer_zero_divisor", "potential"))
        self.assertIn("%MW20", finding["message"])
        site, = finding["locations"]
        self.assertEqual((site["file"], site["line"], site.get("subroutine")), ("case.cpp", line, subroutine))

    def test_taken_call_supplies_divisor_and_skipped_call_keeps_zero(self):
        self.assert_safe(TAKEN_CALL)
        self.assert_potential_zero(TAKEN_CALL.replace("if (plc::input(0)) ", ""), line=7)

    def test_second_call_reaches_hazard_at_original_leaf_source(self):
        self.assert_safe(REPEATED_CALL.replace(
            "    step.call(plc::input(0));\n    step.call(plc::input(0));",
            "    step.call(plc::input(0));",
        ))
        self.assert_potential_zero(REPEATED_CALL, line=4, subroutine=0)

    def test_conditional_return_continues_master_without_leaf_suffix(self):
        self.assert_safe(EARLY_RETURN)
        self.assert_potential_zero(
            EARLY_RETURN.replace(" && !plc::input(1)", ""), line=11,
        )

    def test_rejected_strict_build_keeps_published_generation(self):
        output = self.folder / "published"
        self.source.write_text(TAKEN_CALL)
        valid = self.run_cli("compile", self.source, "--template", TEMPLATE, "--strict", "-o", output)
        self.assertEqual(valid.returncode, 0, valid.stderr)
        active = output.resolve()
        files = {path.name: path.read_bytes() for path in active.iterdir()}

        self.source.write_text(TAKEN_CALL.replace("if (plc::input(0)) ", ""))
        rejected = self.run_cli("compile", self.source, "--template", TEMPLATE, "--strict", "-o", output)
        self.assertEqual(rejected.returncode, 1, rejected.stderr)
        self.assertIn("case.cpp:7:", rejected.stderr)
        self.assertIn("can use a zero divisor (%MW20)", rejected.stderr)
        self.assertEqual(output.resolve(), active)
        self.assertEqual({path.name: path.read_bytes() for path in active.iterdir()}, files)
