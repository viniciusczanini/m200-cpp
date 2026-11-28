"""Verify the optional M-bank reduction over real compiler output."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from m200.bits import memory_bits_used
from m200.frontend import compile_source
from m200.ladder_lowering import lower_proved_phase_dispatch
from m200.native_bit_compaction import NATIVE_BIT_COMPACTION_PROOFS, lower_proved_bit_compaction
from m200.project import load_project, write_project
from m200.proof_replay import replay_proof
from m200.series_proof import Proof, accept_rewrite, prove_series


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "examples/compiler_reliability/interlock/interlock.cpp"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_timer_10ms.smbp"
LEVEL = "FunctLevelMan21_0"


class NativeBitCompactionTests(unittest.TestCase):
    def test_compaction_uses_owned_bits_and_preserves_source_locations(self):
        original = compile_source(SOURCE)
        for program in (original, lower_proved_phase_dispatch(original, LEVEL)):
            with self.subTest(dispatch=program is not original):
                compact = lower_proved_bit_compaction(program, LEVEL, owned_bits=program._compiler_owned_bits)
                self.assertEqual(memory_bits_used(program), set(range(6)))
                self.assertEqual(memory_bits_used(compact), set(range(3)))
                checks = compact.metadata[NATIVE_BIT_COMPACTION_PROOFS]
                self.assertEqual((checks["removed_bits"], checks["reused_conflict_bits"]), (3, 1))
                self.assertEqual(compact.rungs[-2:], [
                    ["LD %I0.0", "AND %I0.1", "ST %Q0.4"], ["LD %M2", "ST %Q0.5"],
                ])
                self.assertFalse(any("LD %TM0.Q" in rung for rung in compact.rungs))
                self.assertTrue(any("BLK %TM0" in rung and "LD Q" in rung and "ST %M2" in rung
                                    for rung in compact.rungs))
                self.assertEqual([origin["line"] for origin in compact.metadata["rung_origins"][-6:]], list(range(47, 53)))
                with TemporaryDirectory() as directory:
                    path = Path(directory) / "compact.smbp"
                    write_project(compact, TEMPLATE, path)
                    self.assertEqual(load_project(path).rungs, compact.rungs)

    def test_conflict_reread_cannot_use_the_recycled_latch(self):
        old = ["LD %I0.0", "AND %I0.1", "ST %M2"]
        shared = ["LD %I0.0", "AND %I0.1", "ST %M0"]
        overwrite = ["LD 1", "ST %M0"]
        before = [old, overwrite, ["LD %M2", "ST %Q0.4"]]
        candidate = [shared, overwrite, ["LD %I0.0", "AND %I0.1", "ST %Q0.4"]]
        scope = {"private_bits": ["%M0", "%M2"], "dead_bits": ["%M0", "%M2"]}
        self.assertEqual(prove_series(before, candidate, **scope).status, "proved")

        mutant = [shared, overwrite, ["LD %M0", "ST %Q0.4"]]
        result = prove_series(before, mutant, **scope)
        self.assertEqual(result.status, "disproved")
        checks = {}
        accept_rewrite(checks, result, before, mutant, **scope)
        replay = replay_proof(checks["counterexamples"][0])
        self.assertEqual(replay["status"], "counterexample_reproduced")
        self.assertFalse(replay["observations"]["original"]["bits"]["%Q0.4"])
        self.assertTrue(replay["observations"]["candidate"]["bits"]["%Q0.4"])

    def test_conflict_only_proof_inconclusive_preserves_four_bit_compaction(self):
        program = compile_source(SOURCE)

        def selected(original, candidate, **options):
            if ["LD %I0.0", "AND %I0.1", "ST %Q0.4"] in candidate:
                return Proof("inconclusive", "test conflict proof budget")
            return prove_series(original, candidate, **options)

        with patch("m200.native_bit_compaction.prove_series", side_effect=selected):
            fallback = lower_proved_bit_compaction(program, LEVEL, owned_bits=program._compiler_owned_bits)
        self.assertEqual(memory_bits_used(fallback), set(range(4)))
        self.assertEqual(fallback.metadata[NATIVE_BIT_COMPACTION_PROOFS]["first_inconclusive"],
                         "test conflict proof budget")
        self.assertEqual(fallback.rungs[-2:], [["LD %M2", "ST %Q0.4"], ["LD %M3", "ST %Q0.5"]])

    def test_no_ownership_or_failed_proof_keeps_original(self):
        program = compile_source(SOURCE)
        for ownership in ((), program._compiler_owned_bits - {3}):
            self.assertIs(lower_proved_bit_compaction(program, LEVEL, owned_bits=ownership), program)
        with patch("m200.native_bit_compaction.prove_series", return_value=Proof("inconclusive", "test budget")):
            fallback = lower_proved_bit_compaction(program, LEVEL, owned_bits=program._compiler_owned_bits)
        self.assertEqual(fallback.rungs, program.rungs)
        self.assertEqual(fallback.symbols, program.symbols)
        self.assertEqual(fallback.metadata[NATIVE_BIT_COMPACTION_PROOFS]["first_inconclusive"], "test budget")

    def test_compaction_replays_an_early_scalar_output_before_a_later_read_fault(self):
        program = compile_source(SOURCE)
        program.rungs[-3][0] = "LD [%MW60=2]"
        fallback = lower_proved_bit_compaction(program, LEVEL, owned_bits=program._compiler_owned_bits)
        self.assertEqual(fallback.rungs, program.rungs)
        self.assertEqual(memory_bits_used(fallback), set(range(6)))
        witness, = fallback.metadata[NATIVE_BIT_COMPACTION_PROOFS]["counterexamples"]
        replay = replay_proof(witness)
        self.assertEqual(replay["status"], "counterexample_reproduced")
        self.assertEqual(replay["observations"]["original"]["fault"], "%MW60")
        self.assertEqual(replay["observations"]["candidate"]["fault"], "%MW60")
        self.assertEqual(replay["observations"]["original"]["writes"], [])
        self.assertEqual(replay["observations"]["candidate"]["writes"][0][0], "%Q0.0")

    def test_relocation_requires_definition_before_the_first_latch_use(self):
        for cell in (3, 4, 5):
            for inserted in ([f"LD %M{cell}", "ST %Q0.6"], ["LD 0", f"S %M{cell}"]):
                with self.subTest(rung=inserted):
                    program = compile_source(SOURCE)
                    program.rungs.insert(1, inserted)
                    program.metadata["rung_origins"].insert(1, {})
                    self.assertIs(lower_proved_bit_compaction(program, LEVEL, owned_bits=program._compiler_owned_bits), program)

    def test_scan_preserves_the_mirror_and_falls_back_for_unproved_or_public_scratch(self):
        from m200.native_bit_compaction import NATIVE_EDGE_SCAN_PROOFS, lower_proved_edge_scan

        program = compile_source(SOURCE)
        ownership = program._compiler_owned_bits
        candidate = lower_proved_edge_scan(program, LEVEL, owned_bits=ownership)
        self.assertEqual(candidate.rungs[-4:], program.rungs[-4:])
        self.assertEqual(candidate.symbols, program.symbols)
        self.assertEqual(candidate.metadata[NATIVE_EDGE_SCAN_PROOFS]["instructions_removed"], 3)
        self.assertIs(lower_proved_edge_scan(program, LEVEL, owned_bits=ownership - {0}), program)
        with patch("m200.native_bit_compaction.prove_series", return_value=Proof("inconclusive", "test budget")):
            fallback = lower_proved_edge_scan(program, LEVEL, owned_bits=ownership)
        self.assertEqual(fallback.rungs, program.rungs)
        self.assertEqual(fallback.metadata[NATIVE_EDGE_SCAN_PROOFS]["first_inconclusive"], "test budget")
