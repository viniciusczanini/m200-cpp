"""Export a labeled native OR-mask without scratch or reordered fault effects."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

from m200.bits import memory_bits_used
from m200.frontend import compile_source
from m200.il import Machine
from m200.model import CompileError, Program
from m200.native import run_native
from m200.project import load_project, write_project
from m200.reverse import to_cpp
from m200.series_proof import Proof, prove_series


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_memory.smbp"
OR_RUNG = ["%L4:", "LD %M0", "OR %M1", "AND %M16", "ST %Q0.0"]


class ObservedMachine(Machine):
    def __init__(self, program):
        self.output_writes = []
        self.fault_operand = None
        super().__init__(program)

    def write(self, operand, value):
        super().write(operand, value)
        if operand.startswith("%Q"):
            self.output_writes.append((operand, value))

    def read(self, operand, inputs):
        try:
            return super().read(operand, inputs)
        except CompileError:
            self.fault_operand = operand
            raise


class LabeledNativeOrTests(unittest.TestCase):
    def setUp(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        temporary = TemporaryDirectory(prefix="labeled-native-or-", dir=output)
        self.addCleanup(temporary.cleanup)
        self.native = Path(temporary.name) / "labeled-or.smbp"

    def test_same_label_and_graph_export_with_all_1024_memory_bits_in_use(self):
        program = Program([
            ["LD %I0.0", "JMPC %L4"],
            ["LD 1", "ST %Q0.3"],
            OR_RUNG,
            *[["LD 0", f"[%M{start}:16:=0]"] for start in range(0, 1024, 16)],
        ])
        origins = [
            {"file": "labeled-or.il", "line": index + 1, "column": 1}
            for index in range(len(program.rungs))
        ]
        program.metadata["rung_origins"] = origins
        self.assertEqual(len(memory_bits_used(program)), 1024)

        source_map = {}
        native = write_project(program, TEMPLATE, self.native, source_mapping=source_map)
        self.assertEqual(native.rungs, program.rungs)
        self.assertEqual(len(memory_bits_used(native)), 1024)
        mapped = source_map["master"]["rungs"]
        self.assertEqual(len(mapped), len(program.rungs))
        self.assertEqual((mapped[2]["label"], mapped[2]["origins"]), ("%L4", [origins[2]]))

        tree = ElementTree.parse(self.native)
        labeled, = [rung for rung in tree.iter("RungEntity") if rung.findtext("Label") == "%L4"]
        alternative, = [
            node for node in labeled.iter("LadderEntity")
            if node.findtext("Row") == "1" and node.findtext("Descriptor") == "%M1"
        ]
        alternative.find("Descriptor").text = "%M2"
        tree.write(self.native, encoding="utf-8")
        with self.assertRaisesRegex(CompileError, "IL and Ladder graphics do not agree"):
            load_project(self.native)

    def test_jump_and_fallthrough_keep_first_fault_and_public_write_order(self):
        original = Program([
            ["LD %I0.4", "ST %M1"],
            ["LD %I0.5", "ST %M16"],
            ["LD %I0.1", "[%MW20:=1 / 0]"],
            ["LD %I0.1", "[%M0:16:=%MW20]"],
            ["LD %I0.2", "[%MW21:=1 / 0]"],
            ["LD %I0.2", "[%M16:16:=%MW21]"],
            ["LD %I0.3", "ST %M0"],
            ["LD 1", "ST %Q0.2"],
            ["LD %I0.0", "JMPC %L4"],
            ["LD 1", "ST %Q0.3"],
            OR_RUNG,
            ["LD 1", "ST %Q0.1"],
        ])
        native = write_project(original, TEMPLATE, self.native)
        for route, program in (("IL", original), ("SMBP", native)):
            for jump in (False, True):
                for case, enabled, fault, result in (
                    ("right-before-guard", (1, 2), "%M1", None),
                    ("true-left-skips-right-but-reads-guard", (1, 2, 3), "%M16", None),
                    ("false-or-skips-guard", (2,), None, False),
                    ("true-left-skips-poisoned-right", (1, 3, 5), None, True),
                    ("true-right-still-reads-poisoned-guard", (2, 4), "%M16", None),
                ):
                    with self.subTest(route=route, jump=jump, case=case):
                        vm = ObservedMachine(program)
                        inputs = {0: jump, **{pin: True for pin in enabled}}
                        writes = [("%Q0.2", True)]
                        if not jump:
                            writes.append(("%Q0.3", True))
                        if fault is None:
                            vm.step(inputs, dt_ms=0)
                            writes.extend([("%Q0.0", result), ("%Q0.1", True)])
                        else:
                            with self.assertRaisesRegex(CompileError, "integer division by zero"):
                                vm.step(inputs, dt_ms=0)
                        self.assertEqual(vm.fault_operand, fault)
                        self.assertEqual(vm.output_writes, writes)
        self.assertIn(OR_RUNG, native.rungs)

    def test_reconstructed_cpp_round_trips_at_full_memory_with_native_jump_target(self):
        original = Program([
            ["LD %I0.1", "ST %M0"],
            ["LD %I0.2", "ST %M1"],
            ["LD %I0.3", "ST %M16"],
            ["LD 0", "ST %Q0.1"],
            ["LD %I0.0", "JMPC %L4"],
            ["LD 1", "ST %Q0.1"],
            OR_RUNG,
            ["LD 1", "ST %Q0.2"],
            *[["LD 0", f"[%M{start}:16:=0]"] for start in range(0, 1024, 16)],
        ])
        write_project(original, TEMPLATE, self.native)
        imported = load_project(self.native)
        self.assertEqual(len(memory_bits_used(imported)), 1024)
        source = self.native.with_suffix(".cpp")
        source.write_text(to_cpp(imported))

        trace = [
            {"inputs": {pin: bool(mask & (1 << pin)) for pin in range(4)}, "dt_ms": 0}
            for mask in (10, 11, 15, 13, 12, 4)
        ]
        expected = [7, 5, 5, 5, 7, 6]

        def output_masks(rows):
            return [sum(int(bit) << pin for pin, bit in enumerate(row)) for row in rows]

        self.assertEqual(output_masks(run_native(source, trace)), expected)

        rebuilt = compile_source(source)
        self.assertEqual(rebuilt.metadata["native_or_label_translation_validation"]["proved"], 1)
        rebuilt_path = self.native.with_name("recompiled.smbp")
        write_project(rebuilt, TEMPLATE, rebuilt_path)
        native = load_project(rebuilt_path)
        self.assertEqual(len(memory_bits_used(native)), 1024)
        target, = [
            index for index, rung in enumerate(native.rungs)
            if rung[0].startswith("%L") and rung[1:] == OR_RUNG[1:]
        ]
        label = native.rungs[target][0][:-1]
        self.assertIn(["LD %I0.0", f"JMPC {label}"], native.rungs[:target])
        self.assertEqual(native.rungs[target + 1], ["LD 1", "ST %Q0.2"])
        for route, program in (("imported", imported), ("recompiled", native)):
            with self.subTest(route=route):
                vm = Machine(program)
                rows = [vm.step(frame["inputs"], frame["dt_ms"]) for frame in trace]
                self.assertEqual(output_masks(rows), expected)

        rejected = []

        def refuse_anchor(original, candidate, **scope):
            dead = scope.get("dead_bits", ())
            if len(dead) == 1 and original == [["LD 0", "ST " + dead[0]]] and not candidate:
                rejected.append(original)
                return Proof("inconclusive", "test proof budget")
            return prove_series(original, candidate, **scope)

        with patch("m200.emission_cleanup.prove_series", side_effect=refuse_anchor):
            with self.assertRaisesRegex(CompileError, "bit memory allocation does not fit"):
                compile_source(source)
        self.assertEqual(len(rejected), 1)
