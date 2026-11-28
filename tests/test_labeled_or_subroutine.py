"""Round-trip a labeled native OR-mask in the full-memory SR0 profile."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from m200.bits import memory_bits_used
from m200.frontend import compile_source
from m200.il import Machine
from m200.model import CompileError, Program, SubroutineDefinition
from m200.native import run_native
from m200.project import load_project, write_project
from m200.reverse import to_cpp
from m200.subroutine_contexts import static_operand_view


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_subroutine_sr0.smbp"
OR_RUNG = ["%L4:", "LD %M0", "OR %M1", "AND %M16", "ST %Q0.0"]


def fixture():
    master = [
        ["LD %I0.4", "ST %M1"],
        ["LD %I0.5", "ST %M16"],
        ["LD %I0.1", "[%MW20:=1 / 0]"],
        ["LD %I0.1", "[%M0:16:=%MW20]"],
        ["LD %I0.2", "[%MW21:=1 / 0]"],
        ["LD %I0.2", "[%M16:16:=%MW21]"],
        ["LD %I0.3", "ST %M0"],
        ["LD 1", "ST %Q0.2"],
        ["LD %I0.0", "SR0"],
        ["LD 1", "ST %Q0.3"],
        *[["LD 0", f"[%M{start}:16:=0]"] for start in range(0, 1024, 16)],
    ]
    leaf = [
        ["LD 0", "ST %Q0.1"],
        ["LD %I0.6", "JMPC %L4"],
        ["LD 1", "ST %Q0.1"],
        OR_RUNG,
        ["LD 1", "ST %Q0.4"],
        ["END"],
    ]
    origins = [{"file": "labeled-sr0.il", "line": i + 1, "column": 1} for i in range(len(leaf))]
    return Program(master, subroutines={0: SubroutineDefinition(0, "LAB_SR0_LEAF", 2, leaf, origins)})


class LabeledOrSubroutineTests(unittest.TestCase):
    def assert_scan_contract(self, program):
        for jump in (False, True):
            for case, active, fault, result in (
                ("right-first", (1, 2), "%M1", None),
                ("true-left-skips-right", (1, 2, 3), "%M16", None),
                ("false-or-skips-guard", (2,), None, False),
                ("left-enables-while-right-is-indeterminate", (1, 3, 5), None, True),
                ("right-reads-guard", (2, 4), "%M16", None),
                ("right-enables", (4, 5), None, True),
            ):
                with self.subTest(jump=jump, case=case):
                    machine = Machine(program)
                    inputs = {0: True, 6: jump, **{pin: True for pin in active}}
                    writes, faults = [], []
                    read, write = machine.read, machine.write

                    def observe_read(address, image):
                        try:
                            return read(address, image)
                        except CompileError:
                            faults.append(address)
                            raise

                    def observe_write(address, value):
                        write(address, value)
                        if address.startswith("%Q"):
                            writes.append((address, value))

                    expected = [("%Q0.2", True), ("%Q0.1", False)]
                    if not jump:
                        expected.append(("%Q0.1", True))
                    with patch.object(machine, "write", side_effect=observe_write), patch.object(
                        machine, "read", side_effect=observe_read,
                    ):
                        if fault is None:
                            machine.step(inputs, dt_ms=0)
                            expected.extend([("%Q0.0", result), ("%Q0.4", True), ("%Q0.3", True)])
                        else:
                            with self.assertRaisesRegex(CompileError, "integer division by zero"):
                                machine.step(inputs, dt_ms=0)
                    self.assertEqual(faults, [fault] if fault else [])
                    self.assertEqual(writes, expected)

    def test_labeled_sr0_exports_unchanged_with_all_memory_bits_referenced(self):
        original = fixture()
        self.assertEqual(len(memory_bits_used(static_operand_view(original))), 1024)
        self.assert_scan_contract(original)

        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="labeled-or-sr0-", dir=output) as root:
            project = Path(root) / "labeled-or-sr0.smbp"
            source_map = {}
            write_project(original, TEMPLATE, project, source_mapping=source_map)
            imported = load_project(project)
        self.assertEqual(imported.rungs, original.rungs)
        self.assertEqual(imported.subroutines[0].rungs, original.subroutines[0].rungs)
        self.assertEqual(len(memory_bits_used(static_operand_view(imported))), 1024)
        mapped = source_map["subroutines"]["0"]["rungs"][3]
        self.assertEqual(mapped["label"], "%L4")
        self.assertEqual(mapped["origins"], [original.subroutines[0].origins[3]])
        self.assert_scan_contract(imported)


    def test_full_memory_recovered_sr0_keeps_ladder_and_stop_run_leaf_image(self):
        master = [
            ["LD %I0.3", "ST %M0"],
            ["LD %I0.4", "ST %M1"],
            ["LD %I0.5", "ST %M16"],
            ["LD %I0.0", "SR0"],
            ["LD %I0.6", "ST %Q0.3"],
            *[["LD 0", f"[%M{start}:16:=0]"] for start in range(0, 1024, 16)],
        ]
        leaf = [
            ["LD 0", "ST %Q0.1"],
            ["LD 0", "ST %Q0.2"],
            ["LD %I0.1", "JMPC %L4"],
            ["LD 1", "ST %Q0.1"],
            OR_RUNG,
            ["LD %I0.2", "ENDC"],
            ["LD 1", "ST %Q0.2"],
            ["END"],
        ]
        original = Program(master, subroutines={0: SubroutineDefinition(0, "LAB_SR0_LEAF", 2, leaf)})
        frames, expected = [], []
        for inputs, event, output in (
            (64, None, 8),
            (65, None, 14),
            (105, None, 15),
            (107, None, 13),
            (111, None, 9),
            (119, None, 9),
            (23, "stop", 9),  # A scan here would clear the leaf and Master outputs.
            (22, "run", 1),  # The Master runs and changes Q3. SR0 is skipped and Q0 holds.
            (86, None, 9),
            (87, None, 8),
        ):
            frame = {"inputs": {pin: bool(inputs & (1 << pin)) for pin in range(7)}, "dt_ms": 0}
            if event:
                frame["timer_event"] = event
            frames.append(frame)
            expected.append(output)

        def masks(rows):
            return [sum(int(bit) << pin for pin, bit in enumerate(row)) for row in rows]

        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="labeled-sr0-recovered-", dir=output) as root:
            folder = Path(root)
            native_path = folder / "native.smbp"
            write_project(original, TEMPLATE, native_path)
            imported = load_project(native_path)
            source = folder / "recovered.cpp"
            source.write_text(to_cpp(imported))
            self.assertEqual(masks(run_native(source, frames)), expected)

            rebuilt = compile_source(source)
            self.assertEqual(rebuilt.metadata["allocation"]["allocated_bits"], 0)
            rebuilt_path = folder / "rebuilt.smbp"
            write_project(rebuilt, TEMPLATE, rebuilt_path)
            native = load_project(rebuilt_path)

        self.assertEqual(native.rungs, master)
        restored = native.subroutines[0]
        self.assertEqual((restored.name, restored.section_number), ("LAB_SR0_LEAF", 2))
        self.assertEqual(len(restored.rungs), len(leaf))
        label = restored.rungs[4][0]
        self.assertRegex(label, r"^%L[0-9]+:$")
        self.assertEqual(restored.rungs, [
            [line.replace("%L4", label[:-1]) for line in rung]
            for rung in leaf
        ])
        for route, program in (("imported", imported), ("rebuilt IL", rebuilt), ("rebuilt SMBP", native)):
            with self.subTest(route=route):
                self.assertEqual(len(memory_bits_used(static_operand_view(program))), 1024)
                vm = Machine(program)
                observed = [vm.step(**frame) for frame in frames]
                self.assertEqual(masks(observed), expected)
