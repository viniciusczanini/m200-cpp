"""Check the native OR reset and the dominating-input proof for arming."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

from m200.il import Machine, validate
from m200.lower import Lowerer
from m200.model import CompileError, Program
from m200.project import load_project, write_project
from m200.series_proof import Proof, prove_series


FIXTURES = Path(__file__).parent / "fixtures"
TEMPLATE = FIXTURES / "official_tm200ce40t_timer_10ms.smbp"
EDITOR_SAVED = FIXTURES / "official_tm200ce40t_or_reset.smbp"
NATIVE_RESET = ["LDN %I0.2", "OR %M0", "R %M1"]


class NativeOrResetTests(unittest.TestCase):
    def make_program(self, *, computed_conflict=True, label=False, observe_blocked=False, overwrite_conflict=False):
        lower = Lowerer(reserved_words={41, 42})
        conflict = lower.bit("conflict")
        blocked = lower.bit("blocked")
        armed = lower.bit("armed", persistent=True)
        if label:
            lower.rung("LD %I0.3", "JMPC %L0")
        if computed_conflict:
            lower.rung("LD %I0.7", "AND %I0.4", "ST " + conflict)
        else:
            lower.rung("LD %I0.8", "ST " + conflict)
        if label:
            lower.rung("%L0:", "LD 1", "[%MW42:=%MW41]")
        else:
            lower.rung("LD 1", "[%MW42:=%MW41]")
        if overwrite_conflict:
            lower.rung("LD %I0.8", "S " + conflict)
        lower.rung("LD %I0.9", "ANDN " + conflict, "STN " + blocked)
        lower.rung("LD " + blocked, "R " + armed)
        lower.rung("LDN %I0.7", "ANDN %I0.4", "ANDN " + blocked, "S " + armed)
        lower.rung("LD " + armed, "ST %Q0.0")
        lower.rung("LD " + conflict, "ST %Q0.1")
        if observe_blocked:
            lower.rung("LD " + blocked, "ST %Q0.2")
        lower.program.metadata["rung_origins"] = [
            {"file": "generic.cpp", "line": i, "column": 1}
            for i in range(1, len(lower.program.rungs) + 1)
        ]
        result = lower.storage.finalize(lower.program, lower.constants)
        validate(result)
        return result

    def selected(self, rung):
        return len(rung) == 3 and rung[0].startswith("LDN %I0.") and rung[1].startswith("OR %M") and rung[2].startswith("R %M")

    def test_imports_editor_originated_reset_geometry(self):
        origin = json.loads(EDITOR_SAVED.with_suffix(".provenance.json").read_text())
        self.assertEqual(hashlib.sha256(EDITOR_SAVED.read_bytes()).hexdigest(), origin["sha256"])
        program = load_project(EDITOR_SAVED)
        self.assertEqual(program.rungs[origin["rung_index"]], origin["rung"])
        machine = Machine(program)
        for mask, expected in ((4, 1), (5, 1), (7, 2), (6, 0), (4, 1), (5, 1), (1, 0), (5, 0), (4, 1)):
            inputs = {pin: bool(mask & (1 << pin)) for pin in range(3)}
            with self.subTest(mask=mask):
                outputs = machine.step(inputs)
                self.assertEqual(sum(1 << bit for bit, value in enumerate(outputs[:2]) if value), expected)

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "invalid.smbp"
            xml = ElementTree.parse(EDITOR_SAVED)
            rung = list(xml.iter("RungEntity"))[origin["rung_index"]]
            alternative, = (n for n in rung.iter("LadderEntity") if n.findtext("Row") == "1")
            alternative.find("ChosenConnection").text = "Left, Right"
            xml.write(path, encoding="utf-8")
            with self.assertRaisesRegex(CompileError, "IL and Ladder graphics do not agree"):
                load_project(path)

    def test_direct_reset_round_trips_without_scalar_expansion(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "or-reset.smbp"
            program = write_project(Program([NATIVE_RESET]), TEMPLATE, path)
            self.assertEqual(program.rungs, [NATIVE_RESET])
            self.assertEqual(load_project(path).rungs, [NATIVE_RESET])
            for permission, conflict, expected in ((True, False, True), (False, False, False), (True, True, False)):
                machine = Machine(program)
                machine.write("%M0", conflict)
                machine.write("%M1", True)
                machine.step({2: permission})
                self.assertEqual(machine.read("%M1", {}), expected)

    def test_generic_arming_pattern_retains_origins_and_requires_proof(self):
        optimized = self.make_program()
        index, = [i for i, rung in enumerate(optimized.rungs) if self.selected(rung)]
        self.assertEqual(optimized.rungs[index][0], "LDN %I0.9")
        self.assertEqual(optimized.rungs[index + 1][:3], ["LDN %I0.7", "ANDN %I0.4", "AND %I0.9"])
        self.assertEqual([origin["line"] for origin in optimized.metadata["rung_origins"][index:index + 2]], [4, 5])

        def reject_only_guard(original, candidate, **scope):
            if any(self.selected(rung) for rung in candidate):
                return Proof("inconclusive", "test budget")
            return prove_series(original, candidate, **scope)

        with patch("m200.copy_fusion.prove_series", side_effect=reject_only_guard):
            fallback = self.make_program()
        self.assertFalse(any(self.selected(rung) for rung in fallback.rungs))
        self.assertEqual(len(fallback.rungs), len(optimized.rungs) + 1)

    def test_missing_conflict_premise_has_a_concrete_witness(self):
        before = [
            ["LD %I0.2", "ANDN %M0", "STN %M2"],
            ["LD %M2", "R %M1"],
            ["LDN %I0.0", "ANDN %I0.1", "ANDN %M2", "S %M1"],
        ]
        after = [NATIVE_RESET, ["LDN %I0.0", "ANDN %I0.1", "AND %I0.2", "S %M1"]]
        scope = {"private_bits": ("%M2",), "dead_bits": ("%M2",), "known_bits": ("%M0", "%M1")}
        proof = prove_series(before, after, **scope)
        self.assertEqual(proof.status, "disproved")
        self.assertNotEqual(proof.counterexample["original"]["bits"]["%M1"],
                            proof.counterexample["candidate"]["bits"]["%M1"])

        for reason in ({"computed_conflict": False}, {"label": True}, {"observe_blocked": True}):
            with self.subTest(reason=reason):
                program = self.make_program(**reason)
                self.assertFalse(any(self.selected(rung) for rung in program.rungs))

    def test_overwrite_between_conflict_and_reset_invalidates_the_proof(self):
        program = self.make_program(overwrite_conflict=True)
        self.assertFalse(any(self.selected(rung) for rung in program.rungs))
        validation = program.metadata["arming_guard_translation_validation"]
        self.assertEqual(validation["disproved"], 1)
        witness = validation["counterexamples"][0]["witness"]
        self.assertEqual(witness["state"]["bits"]["%I0.8"], True)
