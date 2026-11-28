"""Coalesce adjacent output mirrors with their precise read and write order."""

import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

from m200.emission_cleanup import pack_output_mirrors
from m200.frontend import compile_source
from m200.il import Machine
from m200.lower import Lowerer
from m200.model import Program
from m200.project import write_project

from m200.series_proof import Proof, prove_series


SOURCES = tuple(f"%M{i}" for i in range(4))
MIRRORS = [[f"LD {source}", f"ST %Q0.{index}"] for index, source in enumerate(SOURCES)]
PACKED = [["LD 1", "[%Q0.0:4:=%M0:4]"]]
FIXTURES = Path(__file__).parent / "fixtures"
FEEDBACK = FIXTURES.parents[1] / "examples/compiler_reliability/feedback/feedback.cpp"


class PackedOutputProofTests(unittest.TestCase):
    def test_proven_defined_sources_preserve_every_output_write(self):
        proof = prove_series(MIRRORS, PACKED, known_bits=SOURCES)
        self.assertEqual(proof.status, "proved", proof)

    def test_unknown_late_bit_rejects_packing_after_earlier_scalar_writes(self):
        proof = prove_series(MIRRORS, PACKED, known_bits=SOURCES[:-1])
        self.assertEqual(proof.status, "disproved", proof)
        self.assertEqual(proof.counterexample["original"]["fault"], "%M3")
        self.assertEqual(proof.counterexample["candidate"]["fault"], "%M3")
        self.assertTrue(proof.counterexample["original"]["writes"])
        self.assertFalse(proof.counterexample["candidate"]["writes"])

    def test_rejects_a_color_plan_that_does_not_preserve_the_original_outputs(self):
        for reason, moves in (("packed sources", {}), ("permutation", {1: 0, 0: 1, 2: 0})):
            with self.subTest(reason=reason):
                lower = Lowerer()
                first = lower.bit("first")
                second = lower.bit("second")
                third = lower.bit("unrelated")
                lower.rung("LD %I0.0", "ST " + first)
                lower.rung("LD %I0.1", "ST " + second)
                lower.rung("LD %I0.2", "ST " + third)
                lower.rung("LD " + third, "ST %Q0.7")
                lower.rung("LD " + first, "ST %Q0.0")
                lower.rung("LD " + second, "ST %Q0.1")
                colors = {first: 1, second: 0, third: 2}
                before = [list(rung) for rung in lower.program.rungs]

                with patch("m200.emission_cleanup.mirror_placement", return_value=(0, moves)):
                    pack_output_mirrors(lower.program, lower.storage.registers, lower.storage.groups,
                                        colors, swap_colors=True)
                physical = Program([
                    [
                        re.sub(r"%M[0-9]+",
                               lambda match: f"%M{colors[match[0]]}" if match[0] in colors else match[0],
                               line)
                        for line in rung
                    ]
                    for rung in lower.program.rungs
                ])
                for inputs, expected in (({0: True}, (True, False, False)), ({1: True, 2: True}, (False, True, True))):
                    row = Machine(physical).step(inputs, dt_ms=0)
                    self.assertEqual((row[0], row[1], row[7]), expected)
                self.assertEqual(lower.program.rungs, before)
                self.assertEqual(colors, {first: 1, second: 0, third: 2})
                rejected, = lower.program.metadata["packed_output_translation_validation"]["placement_counterexamples"]
                self.assertIn(reason, rejected["reason"])

    def test_feedback_reuses_existing_colors_and_retains_all_source_origins(self):
        program = compile_source(FEEDBACK)
        inline_copy = "OPER " + PACKED[0][1]
        index, = (i for i, rung in enumerate(program.rungs) if inline_copy in rung)
        origin = program.metadata["rung_origins"][index]
        self.assertEqual([loc["line"] for loc in origin["coalesced_origins"][:4]], [39, 40, 41, 42])
        self.assertEqual(program.metadata["allocation"]["allocated_bits"], len(SOURCES))
        self.assertEqual(program.metadata["packed_output_translation_validation"]["proved"], 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "packed-feedback.smbp"
            exported = write_project(program, FIXTURES / "official_tm200ce40t_timer_10ms.smbp", path)
            self.assertTrue(any(inline_copy in rung for rung in exported.rungs))
            comments = [rung.findtext("MainComment") for rung in ElementTree.parse(path).iter("RungEntity")]
            self.assertTrue(any(all(f"feedback.cpp:{line}:" in comment for line in (39, 40, 41, 42))
                                for comment in comments))

    def test_inconclusive_proof_keeps_original_physical_layout_and_scalar_writes(self):
        def cannot_prove_copy(before, after, **scope):
            if after == PACKED:
                return Proof("inconclusive", "forced packed output proof limit")
            return prove_series(before, after, **scope)

        with patch("m200.emission_cleanup.prove_series", side_effect=cannot_prove_copy):
            program = compile_source(FEEDBACK)
        self.assertEqual(program.rungs[-5:-1], MIRRORS)
        self.assertFalse(any(PACKED[0][1] in line for rung in program.rungs for line in rung))
        self.assertEqual(program.metadata["allocation"]["allocated_bits"], len(SOURCES))
        self.assertEqual(program.metadata["packed_output_translation_validation"]["inconclusive"], 1)

    def test_aligned_high_half_packs_private_mirrors_and_keeps_public_mirrors_scalar(self):
        lower = Lowerer(reserved={8, 9})
        first = lower.bit("one", persistent=True)
        second = lower.bit("other", persistent=True)
        lower.rung("LD " + first, "ST %Q0.8")
        lower.rung("LD " + second, "ST %Q0.9")
        lower.rung("LD %M8", "ST %Q0.0")
        lower.rung("LD %M9", "ST %Q0.1")
        result = lower.storage.finalize(lower.program, lower.constants, share_temporaries=False)
        self.assertEqual(result.rungs, [
            ["LD 1", "[%Q0.8:2:=%M0:2]"], ["LD %M8", "ST %Q0.0"], ["LD %M9", "ST %Q0.1"],
        ])
