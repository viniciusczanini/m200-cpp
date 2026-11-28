"""Check lossless WORD/DWORD conversion rewrites against the scan VM."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from m200.check import check_source
from m200.frontend import compile_source
from m200.il import Machine
from m200.model import Program
from m200.proof_replay import replay_proof
from m200.series_proof import accept_rewrite, prove_series


TEMPLATE = Path(__file__).parent / "fixtures/official_tm200ce40t_memory.smbp"


class WordConversionProofTests(unittest.TestCase):
    def test_absolute_value_preserves_observable_overflow_and_raw_backing(self):
        original = [["LD %I0.0", "[%MD30:=ABS(%MD20)]"]]
        wrong = [["LD %I0.0", "[%MD30:=-2147483648]"]]
        minimum = [["LD 1", "[%MD20:=-2147483648]"]]
        proof = prove_series([*minimum, *original], [*minimum, *wrong])
        self.assertEqual(proof.status, "disproved")
        trace = {}
        accept_rewrite(trace, proof, minimum + original, minimum + wrong)
        replay = replay_proof(trace["counterexamples"][0])
        self.assertEqual(replay["status"], "counterexample_reproduced")
        observations = replay["observations"]
        self.assertTrue(observations["original"]["bits"]["%S18"])
        self.assertFalse(observations["candidate"]["bits"]["%S18"])

        machine = Machine(Program(original))
        machine.words[30:32] = [123, 456]
        machine.indeterminate.words[21] = (0x8000, "high half unavailable")
        machine.step({0: True})
        self.assertEqual(machine.words[30:32], [123, 456])
        self.assertEqual(machine.indeterminate.words[30], (0xFFFF, "high half unavailable"))
        self.assertEqual(machine.indeterminate.words[31], machine.indeterminate.words[30])
        self.assertFalse(machine.arithmetic.overflow)

    def test_projection_requires_both_halves_of_the_source_to_be_defined(self):
        for operation, selected, other in (("LW", 20, 21), ("HW", 21, 20)):
            with self.subTest(operation=operation):
                original = [["LD %I0.0", f"[%MW30:={operation}(%MD20)]"]]
                raw_half = [["LD %I0.0", f"[%MW30:=%MW{selected}]"]]
                self.assertEqual(prove_series(original, raw_half, known_words=["%MW20", "%MW21"]).status, "proved")
                scope = {"known_words": [f"%MW{selected}"]}
                proof = prove_series(original, raw_half, **scope)
                self.assertEqual(proof.status, "disproved")
                self.assertIn(f"%MW{other}", proof.counterexample["state"]["indeterminate"])
                results = {}
                accept_rewrite(results, proof, original, raw_half, **scope)
                self.assertEqual(replay_proof(results["counterexamples"][0])["status"], "counterexample_reproduced")

    def test_concat_writes_low_first_and_unknown_operands_keep_destination_backing(self):
        original = [["LD %I0.0", "[%MD24:=CONCATW(%MW20,%MW21)]"]]
        raw_copies = [["LD %I0.0", "[%MW24:=%MW20]"], ["LD %I0.0", "[%MW25:=%MW21]"]]
        self.assertEqual(prove_series(original, raw_copies, known_words=["%MW20", "%MW21"]).status, "proved")
        self.assertEqual(prove_series(original, raw_copies).status, "disproved")

        # The conversion reads both halves before writing even when an input
        # aliases the destination. A late operand read changes the result.
        overlapping = [["LD 1", "[%MD20:=CONCATW(%MW21,%MW20)]"]]
        serial = [["LD 1", "[%MW20:=%MW21]"], ["LD 1", "[%MW21:=%MW20]"]]
        self.assertEqual(prove_series(overlapping, serial, known_words=["%MW20", "%MW21"]).status, "disproved")
        machine = Machine(Program(original))
        machine.words[24:26] = [123, 456]
        machine.indeterminate.words[20] = (0x80, "low source unavailable")
        machine.indeterminate.words[21] = (0x8000, "high source unavailable")
        machine.step({0: True})
        self.assertEqual(machine.words[24:26], [123, 456])
        self.assertEqual(machine.indeterminate.words[24], (0xFFFF, "low source unavailable"))
        self.assertEqual(machine.indeterminate.words[25], machine.indeterminate.words[24])

    def test_cpp_forwards_three_contextually_defined_conversions_into_public_words(self):
        with TemporaryDirectory() as folder:
            folder = Path(folder)
            source = folder / "word-conversions.cpp"
            source.write_text("""#include <plc.hpp>
void scan() {
    if (plc::input(0)) {
        plc::write_dword(20, -2147450881);
        plc::write_word(24, plc::low_word(plc::read_dword(20)));
        plc::write_word(25, plc::high_word(plc::read_dword(20)));
        plc::write_dword(30, plc::concat_words(plc::read_word(24), plc::read_word(25)));
    }
    plc::output(0, plc::read_dword(30) == -2147450881);
}
""")
            candidate = compile_source(source)
            instructions = [line for row in candidate.rungs for line in row]
            for line in ("[%MW24:=LW(%MD20)]", "[%MW25:=HW(%MD20)]", "[%MD30:=CONCATW(%MW24,%MW25)]"):
                self.assertIn(line, instructions)
            self.assertEqual(candidate.metadata["allocation"]["allocated_words"], 0)
            checks = candidate.metadata["contextual_numeric_copy_translation_validation"]
            self.assertEqual(checks["proved"], 3)
            expected = folder / "expected.json"
            expected.write_text("""[
  {"mask":0, "words":{"24":0,"25":0,"30":0,"31":0}},
  {"mask":1, "words":{"24":32767,"25":-32768,"30":32767,"31":-32768}},
  {"mask":1, "words":{"24":32767,"25":-32768,"30":32767,"31":-32768}}
]""")
            frames = [{}, {"inputs": {0: True}}, {}]
            outcome = check_source(source, frames, template=TEMPLATE, expect=expected,
                                   compare_unoptimized=True, compare_unshared=True)
            self.assertEqual(outcome["frames"], 3)

    def test_cpp_forwards_abs_to_the_defined_destination_and_keeps_guarded_flags(self):
        with TemporaryDirectory() as folder:
            folder = Path(folder)
            source = folder / "abs-i32.cpp"
            source.write_text("""#include <plc.hpp>
void scan() {
    plc::write_dword(20, -7);
    if (plc::input(0)) plc::write_dword(20, -2147483648);
    if (plc::input(1)) plc::clear_arithmetic_error();
    if (plc::input(2))
        plc::write_dword(30, plc::abs_i32(plc::read_dword(20)));
    plc::output(0, plc::system(18));
}
""")
            candidate = compile_source(source)
            self.assertIn("[%MD30:=ABS(%MD20)]", [line for row in candidate.rungs for line in row])
            self.assertEqual(candidate.metadata["allocation"]["allocated_words"], 0)
            expected = folder / "expected.json"
            expected.write_text("""[
  {"mask":0, "words":{"30":7,"31":0}},
  {"mask":0, "words":{"30":7,"31":0}},
  {"mask":1, "words":{"30":0,"31":-32768}},
  {"mask":1, "words":{"30":7,"31":0}},
  {"mask":0, "words":{"30":7,"31":0}}
]""")
            frames = [
                {"inputs": {2: True}}, {"inputs": {0: True}}, {"inputs": {0: True, 2: True}},
                {"inputs": {2: True}}, {"inputs": {1: True}},
            ]
            outcome = check_source(source, frames, template=TEMPLATE, expect=expected,
                                   compare_unoptimized=True, compare_unshared=True)
            self.assertEqual(outcome["frames"], 5)
