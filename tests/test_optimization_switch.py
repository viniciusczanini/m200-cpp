"""Compare optional frontend rewrites against an executable conservative build."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from m200.check import check_source
from m200.cli import main
from m200.frontend import compile_source
from m200.il import Machine
from m200.model import ScanFailure
from m200.project import write_project


TEMPLATE = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"


class OptimizationSwitchTests(unittest.TestCase):
    def test_check_can_compare_a_distinct_temporary_layout_in_both_formats(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source, trace = work / "lifetimes.cpp", work / "trace.json"
            source.write_text("""#include <plc.hpp>
void scan() {
    plc::i16 a=3;
    plc::output(0,a==3);
    plc::i32 b=65538;
    plc::output(1,b==65538);
}
""")
            trace.write_text(json.dumps([{}, {"timer_event": "stop"}, {"timer_event": "run"}]))
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = main([
                    "check", str(source), "--trace", str(trace), "--template", str(TEMPLATE),
                    "--compare-unoptimized", "--compare-unshared",
                ])
            self.assertEqual(result, 0, stderr.getvalue())
            report = json.loads(stdout.getvalue())
            layouts = report["temporary_allocation_comparison"]
            self.assertLess(layouts["shared"]["words"], layouts["unshared"]["words"])
            self.assertTrue(layouts["smbp_checked"])
            self.assertTrue(report["frontend_optimization_comparison"])

    def test_distinct_layout_exposes_shared_raw_backing_after_a_native_abort(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "poisoned.cpp"
            source.write_text("""#include <plc.hpp>
void scan() {
    plc::i16 a=plc::add_i16(plc::read_word(8),1);
    plc::write_word(10,a);
    plc::i16 b=plc::div_i16(1,0);
    plc::write_word(11,b);
    plc::output(0,plc::input(0));
}
""")
            frames = [{"inputs": {"0": True}}]
            options = {"watch_words": [11], "compare_unoptimized": True}
            def omit_interference(registers, _lifetime):
                return {address: set() for address in registers}
            # Simulate an already published bad layout by also bypassing the
            # placement gate. The runtime differential must still find it.
            with patch("m200.allocation.interference", side_effect=omit_interference), patch(
                "m200.allocation.find_placement_conflict", return_value=None,
            ):
                with self.assertRaisesRegex(ScanFailure, "native reference execution failed"):
                    check_source(source, frames, **options)
                with self.assertRaisesRegex(ScanFailure, r"local image mismatch at scan 1 %MW11") as failure:
                    check_source(source, frames, compare_unshared=True, **options)
            routes = failure.exception.observations["routes"]
            self.assertEqual(routes["generated IL"]["words"]["%MW11"]["raw"], 1)
            self.assertEqual(routes["generated IL with distinct temporaries"]["words"]["%MW11"]["raw"], 0)
            self.assertEqual(routes["original C++"]["status"], "aborted")

    def test_disabled_fusion_keeps_both_word_assignments_across_export(self):
        with tempfile.TemporaryDirectory() as output:
            work = Path(output)
            source = work / "ordered_words.cpp"
            source.write_text("""#include <plc.hpp>
void scan() {
    if (plc::input(0)) {
        plc::write_word(4, 32767);
        plc::write_word(5, -32768);
    }
    plc::output(0, plc::read_dword(4) == -2147450881);
}
""")
            optimized = compile_source(source)
            conservative = compile_source(source, optimize=False)
            for mode, program, expected_stores in (
                ("default", optimized, ["[%MD4:=-2147450881]"]),
                ("disabled", conservative, ["[%MW4:=32767]", "[%MW5:=-32768]"]),
            ):
                exported = write_project(program, TEMPLATE, work / (mode + ".smbp"))
                for candidate in (program, exported):
                    with self.subTest(mode=mode, exported=candidate is exported):
                        stores = [
                            line
                            for rung in candidate.rungs
                            for line in rung
                            if line.startswith(("[%MD4:=", "[%MW4:=", "[%MW5:="))
                        ]
                        self.assertEqual(stores, expected_stores)
                        machine = Machine(candidate)
                        for enabled, expected_output, expected_words in (
                            (False, False, [0, 0]),
                            (True, True, [32767, 32768]),
                            (False, True, [32767, 32768]),
                        ):
                            self.assertEqual(machine.step({0: enabled})[0], expected_output)
                            self.assertEqual(machine.words[4:6], expected_words)
