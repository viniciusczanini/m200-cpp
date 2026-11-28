"""Two packed RUN clears must preserve the process-image write order."""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from m200.frontend import compile_source
from m200.il import Machine
from m200.project import load_project, write_project
from m200.series_proof import Proof, prove_series


FIXTURES = Path(__file__).parent / "fixtures"
SOURCE = FIXTURES.parents[1] / "examples/compiler_reliability/feedback/feedback.cpp"
TEMPLATE = FIXTURES / "official_tm200ce40t_timer_10ms.smbp"
EDITOR_SAVED = FIXTURES / "official_tm200ce40t_paired_packed_clear.smbp"
SPLIT = [["LD %S13", "[%Q0.0:4:=0]"], ["LD %S13", "[%M0:3:=0]"]]
COMBINED = [["LD %S13", "OPER [%Q0.0:4:=0]", "[%M0:3:=0]"]]


class NativeRunPackedPairTests(unittest.TestCase):
    def test_editor_originated_ladder_preserves_adjacent_output_and_memory(self):
        metadata = json.loads(EDITOR_SAVED.with_suffix(".provenance.json").read_text())
        self.assertEqual(sha256(EDITOR_SAVED.read_bytes()).hexdigest(), metadata["sha256"])
        project = load_project(EDITOR_SAVED)
        self.assertEqual(project.rungs[metadata["rung_index"]], metadata["rung"])
        machine = Machine(project)
        for inputs, expected in ((0, 0), (2, 255), (3, 128), (2, 255), (0, 255), (1, 128), (0, 128)):
            observed = machine.step({pin: bool(inputs & (1 << pin)) for pin in range(2)})
            self.assertEqual(sum(bit << index for index, bit in enumerate(observed)), expected)

    def test_packed_clears_share_guard_without_reordering_public_writes(self):
        proof = prove_series(SPLIT, COMBINED)
        self.assertEqual(proof.status, "proved", proof)
        reverse = [["LD %S13", "OPER [%M0:3:=0]", "[%Q0.0:4:=0]"]]
        proof = prove_series(SPLIT, reverse)
        self.assertEqual((proof.status, proof.reason), ("disproved", "public write order changes"), proof)

    def test_feedback_uses_pair_and_legacy_level_keeps_separate_operations(self):
        program = compile_source(SOURCE)
        self.assertEqual(program.rungs[:1], COMBINED)
        self.assertEqual(program.metadata["run_packed_pair_translation_validation"]["proved"], 1)
        with TemporaryDirectory() as directory:
            lane = Path(directory)
            native = write_project(program, TEMPLATE, lane / "feedback-current.smbp")
            self.assertEqual(native.rungs[:1], COMBINED)

            template = ET.parse(TEMPLATE)
            template.getroot().find("ManagementLevel").text = "FunctLevelMan7_0"
            legacy_template = lane / "level4.smbp"
            template.write(legacy_template, encoding="utf-8")
            legacy = write_project(program, legacy_template, lane / "feedback-level4.smbp")
            self.assertEqual(legacy.rungs[:2], SPLIT)

    def test_unproved_pair_keeps_both_original_initializers(self):
        def avoid_pair(before, after, **scope):
            if after == COMBINED:
                return Proof("inconclusive", "forced paired-clear proof limit")
            return prove_series(before, after, **scope)

        with patch("m200.emission_cleanup.prove_series", side_effect=avoid_pair):
            result = compile_source(SOURCE)
        self.assertEqual(result.rungs[:2], SPLIT)
        self.assertEqual(result.metadata["run_packed_pair_translation_validation"]["inconclusive"], 1)
        self.assertNotIn(COMBINED[0], compile_source(SOURCE, optimize=False).rungs)
