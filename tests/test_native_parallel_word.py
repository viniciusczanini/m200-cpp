"""Round-trip the exact editor-observed comparison/parallel/operation graph."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree

from m200.il import Machine
from m200.model import CompileError, Program
from m200.project import load_project, write_project


FIXTURES = Path(__file__).parent / "fixtures"
TEMPLATE = FIXTURES / "official_tm200ce40t_timer_10ms.smbp"
EDITOR_SAVED = FIXTURES / "official_tm200ce40t_comparison_parallel_word.smbp"
RUNG = [
    "LD [%MW20=1]", "AND( %I0.0", "ORN %I0.1", "OR %I0.2", ")", "[%MW21:=3]",
]


class NativeParallelWordTests(unittest.TestCase):
    def test_independent_editor_graph_imports_with_its_native_instructions(self):
        origin = json.loads(EDITOR_SAVED.with_suffix(".provenance.json").read_text())
        self.assertEqual(hashlib.sha256(EDITOR_SAVED.read_bytes()).hexdigest(), origin["sha256"])
        program = load_project(EDITOR_SAVED)
        self.assertEqual(program.rungs[origin["rung_index"]], origin["rung"])
        machine = Machine(program)
        truth_table = (
            False, False, False, False, False, False, False, False,
            True, True, False, True, True, True, True, True,
        )
        for mask, expected in enumerate(truth_table):
            inputs = {pin: bool(mask & (1 << pin)) for pin in range(4)}
            with self.subTest(mask=mask):
                self.assertEqual(machine.step(inputs)[0], expected)

    def test_exact_native_graph_round_trips_all_combinations(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "comparison-parallel.smbp"
            native = write_project(Program([RUNG]), TEMPLATE, path)
            self.assertEqual(native.rungs, [RUNG])
            self.assertEqual(load_project(path).rungs, [RUNG])

            results_for_word_one = (3, 3, 9, 3, 3, 3, 3, 3)
            machine = Machine(native)
            for comparison in (0, 1):
                for mask in range(8):
                    with self.subTest(comparison=comparison, mask=mask):
                        machine.words[20:22] = [comparison, 9]
                        inputs = {pin: bool(mask & (1 << pin)) for pin in range(3)}
                        machine.step(inputs)
                        expected = results_for_word_one[mask] if comparison else 9
                        self.assertEqual(machine.words[21], expected)

            machine.indeterminate.words[20] = (1, "unknown comparison operand")
            with self.assertRaisesRegex(CompileError, "unknown comparison operand"):
                machine.step()
            self.assertEqual(machine.words[21], 3)

    def test_changing_native_branch_contact_cannot_pass_import(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "comparison-parallel.smbp"
            write_project(Program([RUNG]), TEMPLATE, path)
            xml = ElementTree.parse(path)
            elements = [
                tuple(node.findtext(field) for field in ("ElementType", "Row", "Column", "ChosenConnection"))
                for node in xml.iter("LadderEntity")
                if node.findtext("ElementType") != "Line"
            ]
            self.assertEqual(elements, [
                ("Comparison", "0", "0", "Down, Left, Right"),
                ("VerticalLine", "1", "1", "Up, Down, Right"),
                ("VerticalLine", "2", "1", "Up, Right"),
                ("NormalContact", "0", "2", "Down, Left, Right"),
                ("NegatedContact", "1", "2", "Up, Down, Left"),
                ("NormalContact", "2", "2", "Up, Left"),
                ("Operation", "0", "9", "Left, Right"),
            ])
            contact, = [
                node for node in xml.iter("LadderEntity")
                if node.findtext("Descriptor") == "%I0.1"
            ]
            self.assertEqual(contact.findtext("ElementType"), "NegatedContact")
            contact.find("ElementType").text = "NormalContact"
            xml.write(path, encoding="utf-8")
            with self.assertRaisesRegex(CompileError, "IL and Ladder graphics do not agree"):
                load_project(path)
