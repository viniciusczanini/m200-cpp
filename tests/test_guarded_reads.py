"""Skipped C++ operands must not execute faulting address reads in emitted IL."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from m200.frontend import compile_source
from m200.il import Machine
from m200.model import CompileError
from m200.project import write_project


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_memory.smbp"


class GuardedReadTests(unittest.TestCase):
    def check(self, body, frames, masks):
        staging = ROOT / "output"
        staging.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="guarded-reads-", dir=staging) as directory:
            folder = Path(directory)
            source = folder / "guarded.cpp"
            source.write_text("#include <plc.hpp>\n" + body)
            trace = folder / "trace.json"
            trace.write_text(json.dumps(frames))
            expected = folder / "expected.json"
            expected.write_text(json.dumps([{"mask": mask} for mask in masks]))
            result = subprocess.run(
                [str(ROOT / "m200c"), "check", str(source), "--trace", str(trace),
                 "--expect", str(expected), "--template", str(TEMPLATE),
                 "--compare-unoptimized", "--compare-unshared"],
                cwd=ROOT, text=True, capture_output=True, timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertTrue(report["generated_smbp_vs_il"])
            self.assertTrue(report["frontend_optimization_comparison"])
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

    def test_indexed_constants_change_s20_only_when_evaluated(self):
        self.check("""
plc::WordMemory words{16};
plc::ConstantMemory constants{512};
plc::ConstantWord word{0, 7};
plc::ConstantDword wide{4, 1234};
plc::ConstantReal real{8, 2.5f};
void scan() {
    plc::write_word(0, 0);
    if (plc::input(1)) { plc::write_word(0, -512); }
    plc::clear_index_error();
    plc::output(0, plc::input(0) && plc::read_constant_word_indexed(0, 0) == 7);
    plc::output(1, plc::system(20));
    plc::clear_index_error();
    plc::output(2, !plc::input(0) || plc::read_constant_dword_indexed(4, 0) == 1234);
    plc::output(3, plc::system(20));
    plc::clear_index_error();
    plc::output(4, plc::input(0) && plc::read_constant_real_indexed(8, 0) == 2.5f);
    plc::output(5, plc::system(20));
}""", [{"inputs": {"1": True}}, {"inputs": {"0": True, "1": True}}, {"inputs": {"0": True}}], [4, 63, 21])

    def test_poisoned_word_bit_under_negation_xor_and_helper_is_not_read(self):
        self.check("""
bool negate(bool value) { return !value; }
void scan() {
    plc::write_word(20, 1);
    if (!plc::input(0)) { plc::div_word(20, 1, 0); }
    plc::output(0, plc::input(0) && !plc::read_word_bit(20, 0));
    plc::output(1, !plc::input(0) || negate(plc::read_word_bit(20, 0)));
    plc::output(2, plc::input(0) && (plc::read_word_bit(20, 0) ^ plc::input(1)));
    plc::output(3, true);
}""", [{}, {"inputs": {"0": True}}, {"inputs": {"0": True, "1": True}}], [10, 12, 8])

    def test_taken_poisoned_read_still_aborts_before_later_output(self):
        staging = ROOT / "output"
        staging.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="guarded-word-fault-", dir=staging) as directory:
            source = Path(directory) / "taken.cpp"
            source.write_text("""#include <plc.hpp>
void scan() {
    plc::div_word(20, 1, 0);
    plc::output(0, true);
    plc::output(1, !plc::input(0) || !plc::read_word_bit(20, 0));
    plc::output(2, true);
}
""")
            program = compile_source(source)
            exported = write_project(program, TEMPLATE, Path(directory) / "taken.smbp")
            for route in (program, exported):
                self.assertEqual(Machine(route).step({0: False})[:3], [True, True, True])
                active = Machine(route)
                with patch.object(active, "read", wraps=active.read) as read:
                    with self.assertRaisesRegex(CompileError, "integer division by zero"):
                        active.step({0: True})
                self.assertEqual(read.call_args.args[0], "%MW20:X0")
                self.assertEqual(active.outputs[:3], [True, False, False])
