"""Check dominated guard removal through the normal compiler and SMBP routes."""

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.compiler_reliability.compare_ladder import measure
from m200.emission_cleanup import _shorten_dominated_guards
from m200.frontend import compile_source
from m200.model import Program, Timer
from m200.project import write_project
from m200.proof_replay import replay_proof
from m200.series_proof import Proof, prove_series


ROOT = Path(__file__).resolve().parents[1]
INTERLOCK = ROOT / "examples/compiler_reliability/interlock"
SOURCE = INTERLOCK / "interlock.cpp"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_timer_10ms.smbp"
VALIDATION = "dominated_guard_translation_validation"


def compile_with_limited_proof():
    def prove(original, candidate, **scope):
        if (len(original) > 1 and len(original) == len(candidate)
                and len(original[-1]) == 5 and len(candidate[-1]) == 3):
            return Proof("inconclusive", "test proof budget")
        return prove_series(original, candidate, **scope)

    with patch("m200.emission_cleanup.prove_series", side_effect=prove):
        return compile_source(SOURCE)


class DominatedGuardTests(unittest.TestCase):
    def test_renamed_conditions_require_a_context_without_an_alternate_entry(self):
        original = [
            ["LD %I0.7", "AND %I0.8", "ST %M101"],
            ["LD [%MW245=1]", "AND %I0.22", "ANDN %M101", "ST %M102"],
            ["LDN %I0.7", "ANDN %I0.8", "AND %I0.22", "S %M102"],
            ["LD [%MW42=0]", "AND %M102", "AND %I0.22", "ANDN %M101", "ST %M103"],
        ]
        private_bits = {"%M101", "%M102", "%M103"}
        for alternative in ("valid", "label", "conflicting set", "retentive TON", "dynamic TON"):
            with self.subTest(alternative=alternative):
                program = Program(deepcopy(original))
                if alternative == "label":
                    program.rungs[1].insert(0, "%L2:")
                elif alternative == "conflicting set":
                    program.rungs[2] = ["LD %I0.22", "S %M102"]
                elif alternative.endswith("TON"):
                    program.timers[0] = Timer(
                        "TON", 20, retentive=alternative == "retentive TON",
                        dynamic_preset=alternative == "dynamic TON",
                    )
                    program.rungs.insert(-1, ["BLK %TM0", "LD %I0.1", "IN", "OUT_BLK",
                                              "LD Q", "ST %M104", "END_BLK"])
                source = [{"line": index} for index in range(1, 6)]
                origins = [{} for _ in program.rungs[:-1]] + [{"instruction_origins": source}]
                _shorten_dominated_guards(program, origins, private_bits.__contains__)
                proof = program.metadata[VALIDATION]
                if alternative == "valid":
                    self.assertEqual(proof, {"proved": 1})
                    self.assertEqual(program.rungs[-1], [*original[-1][:2], original[-1][-1]])
                    self.assertEqual(origins[-1]["instruction_origins"], [*source[:2], source[-1]])
                else:
                    status = "disproved" if alternative == "conflicting set" else "inconclusive"
                    self.assertEqual(proof[status], 1)
                    self.assertEqual(program.rungs[-1], original[-1])
                    self.assertEqual(origins[-1]["instruction_origins"], source)
                    if status == "disproved":
                        replayed = replay_proof(proof["counterexamples"][0])
                        self.assertEqual(replayed["status"], "counterexample_reproduced")

    def test_interlock_guard_elision_saves_two_native_instructions(self):
        optimized = compile_source(SOURCE)
        self.assertEqual(sum(map(len, optimized.rungs)), 73)
        self.assertEqual(optimized.metadata[VALIDATION]["proved"], 1)

        baseline = compile_with_limited_proof()
        self.assertEqual(sum(map(len, baseline.rungs)), 75)
        self.assertEqual(baseline.metadata[VALIDATION]["first_inconclusive"], "test proof budget")
        trace = json.loads((INTERLOCK / "trace.json").read_text())
        expected = json.loads((INTERLOCK / "expected.json").read_text())
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="dominated-guard-", dir=output) as directory:
            for name, program, instructions, peak, elements in (
                ("optimized", optimized, 73, 70, 67),
                ("baseline", baseline, 75, 72, 69),
            ):
                with self.subTest(name=name):
                    path = Path(directory) / f"{name}.smbp"
                    # Measure the frontend guard pass independently of the
                    # native input-edge folding now used by default.
                    with patch("m200.native_bit_compaction.lower_proved_edge_scan",
                               side_effect=lambda original, *_args, **_kwargs: original):
                        write_project(program, TEMPLATE, path)
                    result = measure(path, trace, expected)
                    self.assertEqual((result["rungs"], result["il_instructions"],
                                      result["peak_executed_il"]), (24, instructions, peak))
                    self.assertEqual(result["editor_structure"]["logic_elements"], elements)
                    self.assertEqual((result["memory_bits"], result["memory_words"]), (6, 6))

    def test_missing_dominance_can_change_first_fault_or_armed_transition(self):
        baseline = compile_with_limited_proof()
        goal = next(i for i, rung in enumerate(baseline.rungs)
                    if len(rung) == 5 and rung[0] == "LD [%MW50=0]")
        target = baseline.rungs[goal]
        shortened = [*target[:2], target[-1]]
        fault = prove_series([target], [shortened])
        self.assertEqual((fault.status, fault.reason), ("disproved", "first read fault changes"))
        self.assertEqual(fault.counterexample["original"]["fault"], target[3].split()[1])
        self.assertIsNone(fault.counterexample["candidate"]["fault"])

        conflict, armed = (target[i].split()[1] for i in (3, 1))
        start = next(i for i, rung in enumerate(baseline.rungs) if rung[-1] == f"ST {conflict}")
        context = deepcopy(baseline.rungs[start:goal])
        neutral = next(i for i, rung in enumerate(context) if rung[-1] == f"S {armed}")
        context[neutral] = ["LD %I0.2", f"S {armed}"]
        incorrect = prove_series([*context, target], [*context, shortened], ton_indices=(0,))
        self.assertEqual((incorrect.status, incorrect.reason), ("disproved", "final bit image changes"))
        before = incorrect.counterexample["original"]["writes"]
        after = incorrect.counterexample["candidate"]["writes"]
        self.assertEqual(before[:-1], after[:-1])
        stored = target[-1].split()[1]
        self.assertEqual((before[-1], after[-1]), ([stored, False], [stored, True]))
