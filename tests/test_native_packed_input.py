"""Native scalar lowering of guarded partial input strings."""

import tempfile
import unittest
from pathlib import Path

from m200.il import Machine
from m200.model import CompileError, Program
from m200.project import load_project, write_project
from m200.scalar_numeric import Indeterminate


TEMPLATE = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"


class NativePackedInputTests(unittest.TestCase):
    def test_dword_input_sample_defines_both_halves_and_writes_only_after_all_reads(self):
        class RecordingMachine(Machine):
            def __init__(self, program):
                super().__init__(program)
                self.dword_writes = []
                self.sampled = []

            def write_number(self, target, value):
                if target == "%MD8":
                    self.dword_writes.append(value)
                super().write_number(target, value)

            def copy_number(self, target, source):
                copied = super().copy_number(target, source)
                if copied and target == "%MD8":
                    self.dword_writes.append(self.words[8] | self.words[9] << 16)
                return copied

            def read(self, operand, inputs):
                if operand.startswith("%I0."):
                    self.sampled.append(operand)
                return super().read(operand, inputs)

        family = "partial_input_word_native_lowering_validation"
        output = Path(__file__).resolve().parents[1] / "output"
        output.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="packed-dword-input-", dir=output) as temp:
            for start, width in ((0, 1), (16, 2), (16, 3), (8, 16), (0, 17), (0, 24)):
                with self.subTest(start=start, width=width):
                    source = f"%I0.{start}:{width}"
                    raw = Program([["LD %M0", f"[%MD8:={source}]"],
                                   ["LD %MW9:X15", "ST %Q0.0"]])
                    project = Path(temp) / f"dword-{start}-{width}.smbp"
                    saved = write_project(raw, TEMPLATE, project)
                    if width > 2:
                        self.assertEqual(saved.metadata[family], {"proved": 1})
                    native = load_project(project)
                    self.assertFalse(any(source in line for row in native.rungs for line in row))
                    if width > 2:
                        self.assertTrue(any("[%MD8:=%MD" in line
                                            for row in native.rungs for line in row))
                        self.assertFalse(any(":32]" in line for row in native.rungs for line in row))
                    original = [0x872A, 0xABCD, 0xDEFF, 0x953B]
                    samples = [f"%I0.{bit}" for bit in range(start, start + width)]
                    for variant in (raw, native):
                        for enabled, payload in ((False, 0), (True, 0),
                                                 (True, 1 << (width - 1)), (True, (1 << width) - 1)):
                            vm = RecordingMachine(variant)
                            vm.words[7:11] = original.copy()
                            vm.indeterminate.words.update({8: (0x8000, "old low word"),
                                                           9: (0x0001, "old high word")})
                            vm.write("%M0", enabled)
                            inputs = {start + bit: bool(payload & (1 << bit)) for bit in range(width)}
                            self.assertEqual(vm.step(inputs)[0], not enabled)
                            self.assertEqual(vm.sampled, samples if enabled else [])
                            self.assertEqual(vm.dword_writes, [payload] if enabled else [])
                            expected = [original[0], payload & 0xFFFF, payload >> 16, original[3]]
                            self.assertEqual(vm.words[7:11], expected if enabled else original)
                            self.assertEqual(set(vm.indeterminate.words), set() if enabled else {8, 9})
                        vm = RecordingMachine(variant)
                        vm.words[7:11] = original.copy()
                        vm.write("%M0", True)
                        vm.indeterminate_bits[samples[-1]] = Indeterminate("late input unavailable")
                        with self.assertRaisesRegex(CompileError, "late input unavailable"):
                            vm.step({})
                        self.assertEqual(vm.sampled, samples)
                        self.assertEqual(vm.dword_writes, [])
                        self.assertEqual(vm.words[7:11], original)

    def test_dword_input_export_rejects_scratch_words_visible_to_indexed_operands(self):
        raw = Program([["LD 1", "[%MW0:=%MW1[%MW2]]"],
                       ["LD %M0", "[%MD8:=%I0.0:24]"]])
        output = Path(__file__).resolve().parents[1] / "output"
        output.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="packed-dword-indexed-", dir=output) as temp:
            path = Path(temp) / "sample.smbp"
            with self.assertRaisesRegex(CompileError, "packed DWORD inputs.*indexed"):
                write_project(raw, TEMPLATE, path)
            self.assertFalse(path.exists())

    def test_two_input_sample_writes_the_complete_word_once_if_enabled(self):
        class RecordingMachine(Machine):
            def __init__(self, program):
                super().__init__(program)
                self.word_writes = []
                self.input_reads = []

            def write_number(self, target, value):
                super().write_number(target, value)
                if target == "%MW8":
                    self.word_writes.append(value)

            def read(self, operand, inputs):
                if operand in ("%I0.8", "%I0.9"):
                    self.input_reads.append(operand)
                return super().read(operand, inputs)

        raw = Program([
            ["LD 1", "ST %Q0.0"],
            ["LD %I0.2", "[%MW8:=%I0.8:2]"],
            ["LD %MW8:X15", "ST %Q0.1"],
        ])
        output = Path(__file__).resolve().parents[1] / "output"
        output.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="packed-input-", dir=output) as temp:
            path = Path(temp) / "sample.smbp"
            write_project(raw, TEMPLATE, path)
            native = load_project(path)
        self.assertFalse(
            any("%I0.8:2" in line for rung in native.rungs for line in rung), native.rungs,
        )

        for program in (raw, native):
            for (low, high), expected in (
                ((False, False), 0), ((True, False), 1),
                ((False, True), 2), ((True, True), 3),
            ):
                for enabled in (False, True):
                    with self.subTest(exported=program is native, enabled=enabled, low=low, high=high):
                        machine = RecordingMachine(program)
                        machine.words[7:10] = [0xA55A, 0xFEFF, 0x5AA5]
                        outputs = machine.step({2: enabled, 8: low, 9: high})
                        self.assertEqual(machine.words[7:10], [
                            0xA55A, expected if enabled else 0xFEFF, 0x5AA5,
                        ])
                        self.assertEqual(outputs[:2], [True, not enabled])
                        self.assertEqual(machine.word_writes, [expected] if enabled else [])
                        self.assertEqual(machine.input_reads, ["%I0.8", "%I0.9"] if enabled else [])

            for poisoned, reads in (
                (("%I0.8", "%I0.9"), ["%I0.8"]),
                (("%I0.9",), ["%I0.8", "%I0.9"]),
            ):
                with self.subTest(exported=program is native, poisoned=poisoned):
                    machine = RecordingMachine(program)
                    machine.words[8] = 0xFEFF
                    for operand in poisoned:
                        machine.indeterminate_bits[operand] = Indeterminate(f"unavailable {operand}")
                    with self.assertRaisesRegex(CompileError, f"unavailable {poisoned[0]}"):
                        machine.step({2: True, 8: True, 9: True})
                    self.assertEqual(machine.input_reads, reads)
                    self.assertEqual(machine.word_writes, [])
                    self.assertEqual(machine.words[8], 0xFEFF)
                    self.assertEqual(machine.outputs[:2], [True, False])

    def test_partial_input_widths_replace_all_destination_bits(self):
        class RecordingMachine(Machine):
            def __init__(self, program, source):
                super().__init__(program)
                self.source = source
                self.input_reads = []
                self.word_writes = []

            def read(self, operand, inputs):
                if operand in self.source:
                    self.input_reads.append(operand)
                return super().read(operand, inputs)

            def write_number(self, target, value):
                super().write_number(target, value)
                if target == "%MW8":
                    self.word_writes.append(value)

        output = Path(__file__).resolve().parents[1] / "output"
        output.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="packed-widths-", dir=output) as temp:
            for start, width in ((16, 1), (16, 3), (8, 8), (0, 15)):
                with self.subTest(start=start, width=width):
                    guard = "%I0.23"
                    source = [f"%I0.{bit}" for bit in range(start, start + width)]
                    packed = f"%I0.{start}:{width}"
                    raw = Program([
                        ["LD 1", "ST %Q0.0"],
                        ["LD " + guard, f"[%MW8:={packed}]"],
                        ["LD %MW8:X15", "ST %Q0.1"],
                    ])
                    path = Path(temp) / f"width-{width}.smbp"
                    write_project(raw, TEMPLATE, path)
                    native = load_project(path)
                    self.assertFalse(any(packed in line for row in native.rungs for line in row))
                    for program in (raw, native):
                        for level, payload in ((False, 0), (True, 0), (True, (1 << width) - 1),
                                               (True, 1 | (1 << (width - 1)))):
                            machine = RecordingMachine(program, source)
                            machine.words[7:10] = [0xA55A, 0xFEFF, 0x5AA5]
                            inputs = {start + bit: bool(payload & (1 << bit)) for bit in range(width)}
                            inputs[23] = level
                            outputs = machine.step(inputs)
                            self.assertEqual(machine.words[7:10], [
                                0xA55A, payload if level else 0xFEFF, 0x5AA5,
                            ])
                            self.assertEqual(machine.word_writes, [payload] if level else [])
                            self.assertEqual(machine.input_reads, source if level else [])
                            self.assertEqual(outputs[:2], [True, not level])
                        for fault_index in {0, width - 1}:
                            machine = RecordingMachine(program, source)
                            machine.words[8] = 0xFEFF
                            machine.indeterminate_bits[source[fault_index]] = Indeterminate("missing input")
                            with self.assertRaisesRegex(CompileError, "missing input"):
                                machine.step({23: True})
                            self.assertEqual(machine.input_reads, source[:fault_index + 1])
                            self.assertEqual(machine.word_writes, [])
                            self.assertEqual(machine.words[8], 0xFEFF)

    def test_full_word_input_transfer_stays_native(self):
        raw = Program([["LD %I0.23", "[%MW8:=%I0.8:16]"], ["LD %MW8:X15", "ST %Q0.0"]])
        output = Path(__file__).resolve().parents[1] / "output"
        output.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="packed-full-word-", dir=output) as temp:
            path = Path(temp) / "full-word.smbp"
            write_project(raw, TEMPLATE, path)
            self.assertEqual(load_project(path).rungs, raw.rungs)
