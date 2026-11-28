"""Expression edge history must advance before a fallible terminal coil."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from m200.cli import build_artifacts
from m200.il import Machine
from m200.ladder_lowering import normalize
from m200.model import CompileError, Program, SubroutineDefinition
from m200.project import load_project, write_project
from m200.proof_replay import replay_proof
from m200.series_proof import Proof, prove_series


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_memory.smbp"
REJECTED = "provider rejected coil write"


class NativeExpressionFaultOrderTests(unittest.TestCase):
    def test_compact_edge_requires_a_proof_and_publishes_rejected_witnesses(self):
        original = Program(
            [["LD %I0.0", "RISING0", "ST %Q0.0"], ["LD %I0.1", "SR0"]],
            subroutines={
                0: SubroutineDefinition(0, "Falling edge", 2,
                                        [["LD %I0.0", "FALLING0", "ST %Q0.1"]]),
            },
        )
        family = "native_expression_edge_translation_validation"
        sr_family = "native_subroutine_translation_validation"
        work = ROOT / "output"
        work.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="native-expression-proof-", dir=work) as directory:
            output = Path(directory)
            good = build_artifacts(original, output / "good", TEMPLATE)
            self.assertEqual(good["metadata"][family], {"proved": 1})
            self.assertEqual(good["metadata"][sr_family]["0"][family], {"proved": 1})

            def corrupted_history(source, candidate, **scope):
                if "expression_state" in scope:
                    candidate[-1][0] = "LD 0"
                return prove_series(source, candidate, **scope)

            with patch("m200.ladder_lowering.prove_series", side_effect=corrupted_history):
                rejected = build_artifacts(original, output / "fallback", TEMPLATE)
            for family_path in (family, f"{sr_family}/0/{family}"):
                with self.subTest(family=family_path):
                    witness = replay_proof(rejected, family=family_path)
                    self.assertEqual(witness["status"], "counterexample_reproduced")
                    self.assertIn("final bit image changes", witness["observed_differences"])

            def unavailable(source, candidate, **scope):
                if "expression_state" in scope:
                    return Proof("inconclusive", "forced proof limit")
                return prove_series(source, candidate, **scope)

            with patch("m200.ladder_lowering.prove_series", side_effect=unavailable):
                limited = build_artifacts(original, output / "limited", TEMPLATE)
            self.assertEqual(limited["metadata"][family],
                             {"inconclusive": 1, "first_inconclusive": "forced proof limit"})
            variants = (original, *(load_project(output / build / "program.smbp")
                                    for build in ("good", "fallback", "limited")))
            frames = [(True, True), (True, True), (False, False),
                      (False, True), (True, True)]
            for variant in variants:
                vm = Machine(variant)
                self.assertEqual([vm.step({0: signal, 1: call})[:2] for signal, call in frames],
                                 [[True, False], [False, False], [False, False],
                                  [False, True], [True, False]])

    def test_failed_coil_does_not_rearm_expression_edge_in_master_or_sr(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="native-expression-fault-", dir=output) as directory:
            for in_sr in (False, True):
                for source in ("%I0.1", "%Q0.2"):
                    for target, effect in (
                        ("%S9", [("write_bit", "%S9", True)]),
                        ("%SW0:X3", [("read_word", "%SW0", None), ("write_word", "%SW0", 8)]),
                    ):
                        with self.subTest(in_sr=in_sr, source=source, target=target):
                            edge = [f"LD {source}", "RISING0", f"S {target}"]
                            master = [["LD %I0.1", "ST %Q0.2"]]
                            if in_sr:
                                master.append(["LD %I0.0", "SR0"])
                                leaves = {0: SubroutineDefinition(0, "Edge write", 2, [edge])}
                            else:
                                master.append(edge)
                                leaves = {}
                            master.append(["LD 1", "ST %Q0.0"])
                            program = Program(master, subroutines=leaves)
                            normalized = normalize(program)
                            native = write_project(program, TEMPLATE, Path(directory) / "native.smbp")
                            for route, variant in (("IL", program), ("normalized", normalized), ("SMBP", native)):
                                with self.subTest(route=route):
                                    calls = []

                                    def adapter(action, address, value):
                                        calls.append((action, address, value))
                                        if action == "read_word":
                                            return 0
                                        raise CompileError(REJECTED)

                                    vm = Machine(variant, boolean_runtime=adapter)
                                    held = {0: True, 1: True}
                                    with self.assertRaisesRegex(CompileError, REJECTED):
                                        vm.step(held, dt_ms=0)
                                    self.assertFalse(vm.outputs[0])
                                    self.assertTrue(vm.outputs[2])
                                    self.assertTrue(vm.step(held, dt_ms=0)[0])
                                    self.assertTrue(vm.step(held, dt_ms=0, timer_event="stop")[0])
                                    with self.assertRaisesRegex(CompileError, REJECTED):
                                        vm.step(held, dt_ms=0, timer_event="run")
                                    self.assertTrue(vm.step(held, dt_ms=0)[0])
                                    self.assertEqual(calls, effect * 2)
