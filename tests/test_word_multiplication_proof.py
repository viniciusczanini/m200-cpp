"""Exercise signed multiplication with sticky overflow and poisoned operands."""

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


class WordMultiplicationProofTests(unittest.TestCase):
    def test_context_can_establish_a_coefficient_without_fixing_the_other_operand(self):
        dynamic = ["LD %I0.0", "[%MW30:=%MW20 * %MW22]"]
        literal = ["LD %I0.0", "[%MW30:=%MW20 * -3]"]
        self.assertEqual(prove_series([dynamic], [dynamic]).status, "inconclusive")
        gain = ["LD 1", "[%MW22:=-3]"]
        self.assertEqual(prove_series([gain, dynamic], [gain, literal]).status, "proved")

    def test_constant_products_match_signed_limits_on_both_widths(self):
        for bank, width in (("MW", 16), ("MD", 32)):
            minimum, maximum = -(1 << (width - 1)), (1 << (width - 1)) - 1
            for factor in (minimum, -7, -1, 0, 1, 3, 8, maximum):
                if factor:
                    a, b = (minimum, maximum) if factor > 0 else (maximum, minimum)
                    low, high = -(-a // factor), b // factor
                    edges = (low - 1, low, high, high + 1)
                else:
                    edges = ()
                for value in {minimum, maximum, -1, 0, 1, *edges}:
                    if not minimum <= value <= maximum:
                        continue
                    with self.subTest(width=width, factor=factor, value=value):
                        source, dest = f"%{bank}20", f"%{bank}30"
                        seed = ["LD 1", f"[{source}:={value}]"]
                        original = [seed, ["LD 1", f"[{dest}:={source} * {factor}]"]]
                        reversed_args = [seed, ["LD 1", f"[{dest}:={factor} * {source}]"]]
                        signed = ((value * factor - minimum) % (1 << width)) + minimum
                        overflow = not minimum <= value * factor <= maximum
                        constant = [seed, ["LD 1", f"[{dest}:={signed}]"]]
                        self.assertEqual(prove_series(original, reversed_args).status, "proved")
                        self.assertEqual(prove_series(original, constant).status,
                                         "disproved" if overflow else "proved")

    def test_zero_product_does_not_erase_unknown_storage_or_write_a_raw_zero(self):
        original = [["LD %I0.0", "[%MD30:=0 * %MD20]"]]
        folded = [["LD %I0.0", "[%MD30:=0]"]]
        scope = {"known_words": ["%MW20"]}
        proof = prove_series(original, folded, **scope)
        self.assertEqual(proof.status, "disproved")
        self.assertIn("%MW21", proof.counterexample["state"]["indeterminate"])
        result = {}
        accept_rewrite(result, proof, original, folded, **scope)
        self.assertEqual(replay_proof(result["counterexamples"][0])["status"], "counterexample_reproduced")
        machine = Machine(Program(original))
        machine.arithmetic.overflow = True
        machine.words[30:32] = [123, 456]
        machine.indeterminate.words[21] = (0x8000, "high half unavailable")
        machine.step({0: True})
        self.assertEqual(machine.words[30:32], [123, 456])
        self.assertEqual(machine.indeterminate.words[30], (0xFFFF, "high half unavailable"))
        self.assertEqual(machine.indeterminate.words[31], machine.indeterminate.words[30])
        self.assertTrue(machine.arithmetic.overflow)

    def test_cpp_removes_the_private_product_copy_and_preserves_sticky_flags(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "signed-gain.cpp"
            source.write_text("""#include <plc.hpp>
void scan() {
    plc::write_word(20, 10922);
    if (plc::input(0)) plc::write_word(20, 10923);
    if (plc::input(1)) plc::clear_arithmetic_error();
    if (plc::input(2)) plc::write_word(30, plc::mul_i16(plc::read_word(20), 3));
    plc::output(0, plc::system(18));
}
""")
            program = compile_source(source)
            self.assertIn("[%MW30:=%MW20 * 3]", [line for row in program.rungs for line in row])
            self.assertEqual(program.metadata["allocation"]["allocated_words"], 0)
            expected = root / "expected.json"
            expected.write_text("""[
  {"mask":0, "words":{"30":32766}},
  {"mask":0, "words":{"30":32766}},
  {"mask":1, "words":{"30":-32767}},
  {"mask":1, "words":{"30":32766}},
  {"mask":0, "words":{"30":32766}}
]""")
            frames = [
                {"inputs": {2: True}}, {"inputs": {0: True}}, {"inputs": {0: True, 2: True}},
                {"inputs": {2: True}}, {"inputs": {1: True}},
            ]
            stats = check_source(source, frames, template=TEMPLATE, expect=expected,
                                 compare_unoptimized=True, compare_unshared=True)
            self.assertEqual(stats["frames"], 5)
