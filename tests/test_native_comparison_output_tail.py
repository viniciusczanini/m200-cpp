"""Combine WORD comparison outputs with private scalar BOOL mirrors."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from m200.emission_cleanup import pack_comparison_output_tail
from m200.frontend import compile_source
from m200.model import Program
from m200.project import write_project
from m200.series_proof import Proof, prove_series


FIXTURES = Path(__file__).parent / "fixtures"
SOURCE = FIXTURES.parents[1] / "examples/compiler_reliability/interlock/interlock.cpp"
TEMPLATE = FIXTURES / "official_tm200ce40t_timer_10ms.smbp"
COMPARISONS = [[f"LD [%MW0={i + 1}]", f"ST %Q0.{i}"] for i in range(3)]
MIRRORS = [[f"LD %M{i}", f"ST %Q0.{i}"] for i in range(3, 6)]
ORIGINAL = COMPARISONS + MIRRORS
CANDIDATE = [[row[0], f"ST %M{i}"] for i, row in enumerate(COMPARISONS)]
CANDIDATE += [["LD 1", "[%Q0.0:6:=%M0:6]"]]


class ComparisonOutputTailTests(unittest.TestCase):
    def test_same_word_and_defined_bool_mirrors_preserve_writes_and_faults(self):
        scratch = ["%M0", "%M1", "%M2"]
        proof = prove_series(ORIGINAL, CANDIDATE, private_bits=scratch, dead_bits=scratch,
                             known_bits=["%M3", "%M4", "%M5"])
        self.assertEqual(proof.status, "proved", proof)
        proof = prove_series(ORIGINAL, CANDIDATE, private_bits=scratch, dead_bits=scratch,
                             known_bits=["%M3", "%M4"])
        self.assertEqual(proof.status, "disproved", proof)
        self.assertEqual(proof.counterexample["original"]["fault"], "%M5")
        self.assertEqual(proof.counterexample["candidate"]["fault"], "%M5")
        self.assertTrue(proof.counterexample["original"]["writes"])
        self.assertFalse(proof.counterexample["candidate"]["writes"])

    def test_interlock_reuses_existing_bits_and_preserves_six_source_lines(self):
        program = compile_source(SOURCE)
        self.assertEqual(program.rungs[-4:], CANDIDATE)
        self.assertEqual(program.metadata["allocation"]["allocated_bits"], 6)
        lines = [origin["line"] for origin in program.metadata["rung_origins"][-1]["coalesced_origins"]]
        self.assertEqual(lines, [47, 48, 49, 50, 51, 52])
        self.assertEqual([program.symbols[f"%M{i}"] for i in range(3)],
                         [f"compiler_reused_M{i}" for i in range(3)])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "interlock.smbp"
            self.assertEqual(write_project(program, TEMPLATE, path).rungs[-4:], CANDIDATE)
            comment = list(ET.parse(path).iter("RungEntity"))[-1].findtext("MainComment", "")
            self.assertTrue(all(f"interlock.cpp:{line}:" in comment for line in lines))

    def test_unproved_tail_keeps_previous_scalar_outputs_and_colors(self):
        def cannot_prove_tail(before, after, **options):
            if after and after[-1] == CANDIDATE[-1]:
                return Proof("inconclusive", "forced comparison tail proof limit")
            return prove_series(before, after, **options)

        with patch("m200.emission_cleanup.prove_series", side_effect=cannot_prove_tail):
            program = compile_source(SOURCE)
        self.assertEqual(program.rungs[-6:], COMPARISONS + [
            ["LD %M1", "ST %Q0.3"], ["LD %M0", "ST %Q0.4"], ["LD %M2", "ST %Q0.5"],
        ])
        self.assertEqual(program.metadata["comparison_output_tail_translation_validation"]["inconclusive"], 1)

    def test_keeps_a_scan_entry_cell_outside_the_scratch_range(self):
        registers = {f"%M{i}": i for i in range(6)}
        program = Program([list(rung) for rung in ORIGINAL])
        spare_colors = set(registers.values())
        self.assertFalse(pack_comparison_output_tail(program, set(registers), spare_colors, registers, {"%M0"}))
        self.assertEqual(program.rungs, ORIGINAL)
        self.assertEqual(registers, {f"%M{i}": i for i in range(6)})

    def test_rejects_a_placement_that_leaves_the_mirror_sources_unordered(self):
        colors = {f"%M{i}": i for i in range(6)}
        colors["%M3"], colors["%M4"] = colors["%M4"], colors["%M3"]
        previous = colors.copy()
        program = Program([list(rung) for rung in ORIGINAL])
        with patch("m200.emission_cleanup.mirror_placement", return_value=(0, {})):
            self.assertFalse(pack_comparison_output_tail(program, set(colors), set(colors.values()), colors, set()))
        self.assertEqual(program.rungs, ORIGINAL)
        self.assertEqual(colors, previous)
        checks = program.metadata["comparison_output_tail_translation_validation"]
        self.assertEqual(checks["placement_counterexamples"][0]["candidate_colors"], [0, 1, 2, 4, 3, 5])
