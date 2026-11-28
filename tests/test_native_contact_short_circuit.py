"""Preserve potentially faulting contacts across native Ladder normalization."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from m200.boolean_graph import xor_series
from m200.cli import build_artifacts
from m200.il import Machine
from m200.ladder_lowering import normalize
from m200.model import CompileError, Program
from m200.project import load_project, write_project
from m200.proof_replay import replay_proof
from m200.series_proof import Proof, prove_series


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_tm3dq16t.smbp"
FAULT = "indeterminate integer result observed before recovery: integer division by zero"


class NativeContactShortCircuitTests(unittest.TestCase):
    def setUp(self):
        self.output = ROOT / "output"
        self.output.mkdir(exist_ok=True)

    def test_word_comparison_contacts_use_proved_short_circuit_rungs(self):
        family = "native_comparison_contact_translation_validation"
        operand = "[%MW20=%MW21]"
        with TemporaryDirectory(prefix="native-comparison-shortcut-", dir=self.output) as directory:
            for operator in ("AND", "ANDN", "OR", "ORN"):
                with self.subTest(operator=operator):
                    program = Program([
                        ["LD 1", "ST %Q0.3"],
                        ["LD %I0.0", "OR %I0.1", f"{operator} {operand}", "ST %Q0.0"],
                        ["LD 1", "ST %Q0.1"],
                    ], tm3dq16t=True)
                    project = Path(directory) / (operator + ".smbp")
                    native = write_project(program, TEMPLATE, project)
                    self.assertEqual(native.metadata[family], {"proved": 1})
                    self.assertFalse(any("JMPC" in line for row in native.rungs for line in row))
                    for target in (program, load_project(project)):
                        for left in (False, True):
                            for right in (False, True):
                                machine = Machine(target)
                                machine.words[20:22] = [3, 3 if right else 4]
                                expected = {
                                    "AND": left and right, "ANDN": left and not right,
                                    "OR": left or right, "ORN": left or not right,
                                }[operator]
                                self.assertEqual(machine.step({0: left})[:4],
                                                 [expected, True, False, True])
                        skip = operator.startswith("OR")
                        for left in (False, True):
                            machine = Machine(target)
                            machine.indeterminate.words[21] = (0xFFFF, "comparison source")
                            if left == skip:
                                self.assertEqual(machine.step({0: left})[:4],
                                                 [left, True, False, True])
                            else:
                                with self.assertRaisesRegex(CompileError, "comparison source"):
                                    machine.step({0: left})
                                self.assertEqual(machine.outputs[:4], [False, False, False, True])

    def test_comparison_shortcut_rejects_an_eager_read_and_retains_its_replay(self):
        family = "native_comparison_contact_translation_validation"
        comparison = "[%MW20=0]"
        program = Program([
            ["LD %I0.0", f"OR {comparison}", "ST %Q0.0"],
        ], tm3dq16t=True)

        def corrupt(original, candidate, **scope):
            if any("OR " + comparison in row for row in original):
                # XOR eagerly reads its operand even after the guard.
                candidate[0][1] = f"XOR {comparison}"
            return prove_series(original, candidate, **scope)

        def unavailable(original, candidate, **scope):
            if any("OR " + comparison in row for row in original):
                return Proof("inconclusive", "forced proof limit")
            return prove_series(original, candidate, **scope)

        with TemporaryDirectory(prefix="native-comparison-witness-", dir=self.output) as directory:
            for name, prover in (("disproved", corrupt), ("inconclusive", unavailable)):
                output = Path(directory) / name
                with patch("m200.ladder_lowering.prove_series", side_effect=prover):
                    result = build_artifacts(program, output, TEMPLATE)
                self.assertEqual(result["metadata"][family][name], 1)
                if name == "disproved":
                    replayed = replay_proof(result, family=family)
                    self.assertEqual(replayed["status"], "counterexample_reproduced")
                    self.assertIn("first read fault changes", replayed["observed_differences"])
                    self.assertIsNone(replayed["observations"]["original"]["fault"])
                    self.assertEqual(replayed["observations"]["candidate"]["fault"], "%MW20")
                native = load_project(output / "program.smbp")
                self.assertTrue(any("JMPC" in line for row in native.rungs for line in row))
                machine = Machine(native)
                machine.indeterminate.words[20] = (0xFFFF, "must be skipped")
                self.assertTrue(machine.step({0: True})[0])

    def test_tm3_packed_poison_is_read_only_on_taken_negated_contact(self):
        with TemporaryDirectory(prefix="native-short-circuit-", dir=self.output) as directory:
            for op, skips_at in (("ORN", True), ("ANDN", False)):
                for operand in ("%Q1.0", "[%MW20=0]"):
                    with self.subTest(op=op, operand=operand):
                        # The double negation forces the otherwise native
                        # ANDN case through accumulator normalization.
                        extra = ["N", "N"] if op == "ANDN" else []
                        program = Program([
                            ["LD 1", "[%MW20:=1 / 0]"],
                            ["LD 1", "[%Q1.0:16:=%MW20]"],
                            ["LD 1", "ST %Q0.3"],
                            ["LD %I0.0", *extra, f"{op} {operand}", "ST %Q0.0"],
                            ["LD 1", "ST %Q0.1"],
                        ], tm3dq16t=True)
                        normalized = normalize(program)
                        if (op, operand) == ("ORN", "%Q1.0"):
                            proof = normalized.metadata["native_negated_contact_translation_validation"]
                            self.assertEqual(proof["proved"], 1)
                        native = write_project(program, TEMPLATE, Path(directory) / "native.smbp")
                        for label, variant in (("IL", program), ("normalized", normalized), ("SMBP", native)):
                            with self.subTest(route=label):
                                skipped = Machine(variant)
                                self.assertEqual(skipped.step({0: skips_at})[:4],
                                                 [skips_at, True, False, True])
                                with self.assertRaisesRegex(CompileError, FAULT):
                                    skipped.read("%Q1.0", {})

                                taken = Machine(variant)
                                with self.assertRaisesRegex(CompileError, FAULT):
                                    taken.step({0: not skips_at})
                                self.assertEqual(taken.outputs[:4], [False, False, False, True])

    def test_native_series_samples_a_dynamic_contact_only_when_needed(self):
        with TemporaryDirectory(prefix="native-dynamic-contact-", dir=self.output) as directory:
            for op in ("ORN", "XOR"):
                program = Program([
                    ["LD 1", "ST %Q0.3"],
                    ["LD %I0.0", f"{op} %S15", "ST %Q0.0"],
                    ["LD 1", "ST %Q0.1"],
                ], tm3dq16t=True)
                native = write_project(program, TEMPLATE, Path(directory) / "native.smbp")
                for route, variant in (("IL", program), ("normalized", normalize(program)), ("SMBP", native)):
                    for input_level in (False, True):
                        with self.subTest(op=op, route=route, input_level=input_level):
                            calls = []

                            def adapter(action, operand, value):
                                self.assertEqual((action, operand, value), ("read_bit", "%S15", None))
                                calls.append(operand)
                                return len(calls) > 1

                            machine = Machine(variant, boolean_runtime=adapter)
                            self.assertEqual(machine.step({0: input_level})[:4],
                                             [op == "ORN" or input_level, True, False, True])
                            self.assertEqual(calls, [] if op == "ORN" and input_level else ["%S15"])

    def test_xor_keeps_a_native_coil_before_an_expansion_or_provider_write(self):
        with TemporaryDirectory(prefix="native-xor-sink-", dir=self.output) as directory:
            for op, operand, sink in (("XOR", "%I0.1", "%Q1.15"),
                                      ("XOR", "%S15", "%Q1.15"),
                                      ("XORN", "%S15", "%S9")):
                with self.subTest(op=op, operand=operand, sink=sink):
                    program = Program([
                        ["LD 1", "ST %Q0.3"],
                        ["LD %I0.0", f"{op} {operand}", f"ST {sink}"],
                        ["LD 1", "ST %Q0.1"],
                    ], tm3dq16t=True)
                    imported = write_project(program, TEMPLATE, Path(directory) / "xor.smbp")
                    native_xor, = [rung for rung in imported.rungs if xor_series(rung)]
                    self.assertTrue(native_xor[-1].startswith("ST %M"))

                    for left in (False, True):
                        for right in (False, True):
                            expected = (left != right) != (op == "XORN")
                            calls = []

                            def adapter(action, address, value):
                                calls.append((action, address, value))
                                return right if action == "read_bit" else None

                            machine = Machine(imported, boolean_runtime=adapter)
                            image = machine.step({0: left, 1: right})
                            self.assertTrue(image[3])
                            self.assertTrue(image[1])
                            events = [("read_bit", "%S15", None)] if operand == "%S15" else []
                            if sink == "%S9":
                                events.append(("write_bit", "%S9", expected))
                            else:
                                self.assertEqual(image[31], expected)
                            self.assertEqual(calls, events)
