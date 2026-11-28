"""Whole-word selection with the native series OPER and NOT blocks."""

import hashlib
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

from m200.boolean_graph import serial_bool_word
from m200.frontend import compile_source
from m200.il import Machine
from m200.lower import Lowerer
from m200.model import CompileError, Program
from m200.project import load_project, write_project
from m200.scalar_numeric import Indeterminate
from m200.series_proof import Proof, prove_series


FIXTURES = Path(__file__).parent / "fixtures"
TEMPLATE = FIXTURES / "official_tm200ce40t_timer_10ms.smbp"
EDITOR_SAVED = FIXTURES / "official_tm200ce40t_serial_bool_word.smbp"
SELECTOR = ["LD %M0", "OPER [%MW21:=1]", "N", "[%MW21:=0]"]


class NativeBoolWordSelectorTests(unittest.TestCase):
    def test_load_independent_editor_fixture_and_overwrite_all_bits(self):
        origin = json.loads(EDITOR_SAVED.with_suffix(".provenance.json").read_text())
        self.assertEqual(hashlib.sha256(EDITOR_SAVED.read_bytes()).hexdigest(), origin["sha256"])
        project = load_project(EDITOR_SAVED)
        self.assertEqual(project.rungs[origin["rung_index"]], origin["rung"])
        machine = Machine(project)
        for signal, expected in ((False, 0), (True, 1), (False, 0)):
            outputs = machine.step({0: signal})
            self.assertEqual(machine.words[21], expected)
            self.assertEqual(outputs[:2], [not signal, signal])

    def test_selector_round_trip_preserves_whole_word_and_fault_order(self):
        original = [["LD %M0", "[%MW21:=1]"], ["LDN %M0", "[%MW21:=0]"]]
        self.assertEqual(prove_series(original, [SELECTOR]).status, "proved")
        counterexample = [original[0], ["LDN %M0", "[%MW21:=1]"]]
        self.assertEqual(prove_series(counterexample, [SELECTOR]).status, "disproved")
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "selector.smbp"
            exported = write_project(Program([SELECTOR]), TEMPLATE, path)
            self.assertEqual(exported.rungs, [SELECTOR])
            machine = Machine(exported)
            machine.words[21] = 0xFFFF
            machine.indeterminate_bits["%M0"] = Indeterminate("unavailable guard")
            with self.assertRaisesRegex(CompileError, "unavailable guard"):
                machine.step()
            self.assertEqual(machine.words[21], 0xFFFF)

            graph = ElementTree.parse(path)
            not_block, = [node for node in graph.iter("LadderEntity") if node.findtext("ElementType") == "Not"]
            self.assertEqual(not_block.findtext("Column"), "3")
            not_block.find("ElementType").text = "Line"
            graph.write(path, encoding="utf-8")
            with self.assertRaisesRegex(CompileError, "IL and Ladder graphics do not agree"):
                load_project(path)

    def test_compiler_selects_whole_word_at_original_source_statement(self):
        source = Path(__file__).parents[1] / "examples/compiler_reliability/interlock/interlock.cpp"
        optimized = compile_source(source)
        matches = [
            i for i, rung in enumerate(optimized.rungs)
            if len(rung) == 4 and rung[1:] == ["OPER [%MW51:=1]", "N", "[%MW51:=0]"]
        ]
        self.assertEqual(len(matches), 1)
        self.assertEqual(optimized.metadata["word_selector_translation_validation"]["proved"], 1)
        self.assertEqual(
            optimized.metadata["rung_origins"][matches[0]],
            {"file": "interlock.cpp", "line": 44, "column": 5},
        )
        self.assertNotIn("word_selector_translation_validation", compile_source(source, optimize=False).metadata)

        def stop_only_selector_proof(original, candidate, **context):
            if any(serial_bool_word(rung) for rung in candidate):
                return Proof("inconclusive", "forced proof-budget fallback")
            return prove_series(original, candidate, **context)

        with patch("m200.copy_fusion.prove_series", side_effect=stop_only_selector_proof):
            conservative = compile_source(source)
        self.assertEqual(conservative.metadata["word_selector_translation_validation"]["inconclusive"], 1)
        self.assertEqual(
            [rung[-1] for rung in conservative.rungs if rung[-1].startswith("[%MW51:=")],
            ["[%MW51:=1]", "[%MW51:=0]"],
        )

    def test_extra_comparison_of_a_different_kind_reports_a_graph_mismatch(self):
        ordinary = ["LD [%MW21=1]", "ST %Q0.0"]
        cases = ((SELECTOR, "%MW21 = 1"), (ordinary, "%MW21 := 1"))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "malformed.smbp"
            for rung, expression in cases:
                with self.subTest(rung=rung):
                    write_project(Program([rung]), TEMPLATE, path)
                    tree = ElementTree.parse(path)
                    graph, = [
                        node for node in tree.iter("LadderElements")
                        if any(entity.findtext("ElementType") == "Comparison" for entity in node)
                    ]
                    comparison = next(entity for entity in graph if entity.findtext("ElementType") == "Comparison")
                    extra = deepcopy(comparison)
                    extra.find("ComparisonExpression").text = expression
                    extra.find("Column").text = "8"
                    graph.append(extra)
                    tree.write(path, encoding="utf-8")
                    with self.assertRaisesRegex(CompileError, "IL and Ladder graphics do not agree"):
                        load_project(path)

    def test_selector_keeps_repeated_reads_of_user_addressed_memory(self):
        lower = Lowerer({5}, {21})
        lower.rung("LD %M5", "[%MW21:=1]")
        lower.rung("LDN %M5", "[%MW21:=0]")
        program = lower.storage.finalize(lower.program, lower.constants)
        self.assertEqual(program.rungs, [["LD %M5", "[%MW21:=1]"], ["LDN %M5", "[%MW21:=0]"]])
        self.assertNotIn("word_selector_translation_validation", program.metadata)
