"""Validate read-fault termination against the actual local machine."""

import unittest
from unittest.mock import patch

from m200.il import Machine
from m200.model import CompileError, Program, SubroutineDefinition
from m200.source_diagnostics import analyze


class StrictFaultPathTests(unittest.TestCase):
    def observe(self, program, inputs, *, fault, prefix=(), reason="integer division by zero"):
        vm = Machine(program)
        for previous in prefix:
            vm.step(previous, dt_ms=0)
        read, write = vm.read, vm.write
        faults, output_writes = [], []

        def observed_read(address, image):
            try:
                return read(address, image)
            except CompileError:
                faults.append(address)
                raise

        def observed_write(address, value):
            write(address, value)
            if address.startswith("%Q"):
                output_writes.append((address, value))

        with patch.object(vm, "read", side_effect=observed_read), patch.object(
            vm, "write", side_effect=observed_write,
        ):
            if fault is None:
                vm.step(inputs, dt_ms=0)
            else:
                with self.assertRaisesRegex(CompileError, reason):
                    vm.step(inputs, dt_ms=0)
        self.assertEqual(faults, [] if fault is None else [fault])
        return vm, output_writes

    def test_poisoned_comparison_cuts_only_the_path_that_reads_it(self):
        for operator in ("/", "REM"):
            with self.subTest(operator=operator):
                program = Program([
                    ["LD 1", "[%MW20:=0]"],
                    ["LD 1", "[%MW21:=5]"],
                    ["LD %I0.0", f"[%MW21:=12 {operator} %MW20]"],
                    ["LD 1", "ST %Q0.0"],
                    ["LD 1", "ST %Q0.1"],
                    ["LD %I0.0", "AND [%MW21=5]", "S %Q0.0"],
                    ["LDN %I0.0", "R %Q0.1"],
                    ["LD 1", "ST %Q0.2"],
                ])
                vm, writes = self.observe(program, {0: True}, fault="[%MW21=5]")
                self.assertEqual(writes, [("%Q0.0", True), ("%Q0.1", True)])
                self.assertEqual(vm.indeterminate.words[21], (65535, "integer division by zero"))

                vm, writes = self.observe(program, {0: False}, fault=None)
                self.assertEqual(writes, [
                    ("%Q0.0", True), ("%Q0.1", True), ("%Q0.1", False), ("%Q0.2", True),
                ])
                self.assertNotIn(21, vm.indeterminate.words)

                report = analyze(program)
                found = [(d["code"], d["resource"], d["certainty"]) for d in report["diagnostics"]]
                self.assertCountEqual(found, [
                    ("integer_zero_divisor", "%MW21", "potential"),
                    ("multiple_output_writes", "%Q0.1", "potential"),
                ])
                self.assertEqual(report["coverage"]["status"], "complete", report["coverage"])

    def test_double_word_copy_preserves_low_half_poison_and_cuts_sr_continuation(self):
        leaf = [
            ["LD 1", "[%MW21:=7]"],
            ["LD 1", "[%MW20:=12 / %MW26]"],
            ["LD 1", "[%MD30:=%MD20]"],
            ["LD [%MW31=7]", "ST %Q0.1"],
            ["LD [%MW30=0]", "ST %Q0.0"],
            ["LD 1", "ST %Q0.2"],
        ]
        origins = [{} for _ in leaf]
        origins[1] = {"file": "leaf.il", "line": 14, "column": 5}
        program = Program([
            ["LD 1", "[%MW26:=0]"],
            ["LD 1", "ST %Q0.0"],
            ["LD %I0.0", "SR0"],
            ["LD %I0.0", "R %Q0.0"],
            ["LD 1", "ST %Q0.3"],
        ], subroutines={0: SubroutineDefinition(0, "copy divisor result", 2, leaf, origins)})
        vm, writes = self.observe(program, {0: True}, fault="[%MW30=0]")
        self.assertEqual(writes, [("%Q0.0", True), ("%Q0.1", True)])
        self.assertEqual(vm.indeterminate.words[30], (65535, "integer division by zero"))
        self.assertNotIn(31, vm.indeterminate.words)
        self.assertEqual(vm.words[31], 7)

        _, writes = self.observe(program, {0: False}, fault=None)
        self.assertEqual(writes, [("%Q0.0", True), ("%Q0.3", True)])

        report = analyze(program)
        self.assertEqual(len(report["diagnostics"]), 1, report["diagnostics"])
        finding, = report["diagnostics"]
        self.assertEqual((finding["code"], finding["resource"], finding["certainty"]),
                         ("integer_zero_divisor", "%MW20", "potential"))
        self.assertEqual(finding["locations"], [{
            "rung": 2, "instruction": 2, "file": "leaf.il", "line": 14, "column": 5, "subroutine": 0,
        }])
        self.assertEqual(report["coverage"]["status"], "complete", report["coverage"])

    def test_recovery_defines_one_bit_and_eager_group_reads_other_poison(self):
        program = Program([
            ["LD 1", "[%MW22:=0]"],
            ["LD 1", "[%MW20:=12 / %MW22]"],
            ["LD 1", "S %MW20:X0"],
            ["LD %MW20:X0", "ST %Q0.0"],
            ["LD 0", "AND %MW20:X1", "ST %Q0.1"],
            ["LD 0", "AND( %MW20:X1", ")", "ST %Q0.0"],
            ["LD 1", "ST %Q0.2"],
        ])
        vm, writes = self.observe(program, {}, fault="%MW20:X1")
        self.assertEqual(writes, [("%Q0.0", True), ("%Q0.1", False)])
        self.assertEqual(vm.words[20], 1)
        self.assertEqual(vm.indeterminate.words[20], (65534, "integer division by zero"))

        report = analyze(program)
        self.assertEqual([
            (d["code"], d["resource"], d["certainty"]) for d in report["diagnostics"]
        ], [("integer_zero_divisor", "%MW20", "guaranteed")])
        self.assertEqual(report["coverage"]["status"], "complete", report["coverage"])

    def test_packed_expansion_poison_retains_raw_image_until_one_coil_recovers(self):
        program = Program([
            ["LDN %I0.0", "[%Q1.0:16:=-23132]"],
            ["LDN %I0.0", "ENDC"],
            ["LD 1", "[%MW22:=0]"],
            ["LD 1", "[%MW20:=12 / %MW22]"],
            ["LD 1", "[%Q1.0:16:=%MW20]"],
            ["LD 1", "S %Q1.0"],
            ["LD %Q1.0", "ST %Q0.0"],
            ["LD %Q1.1", "ST %Q0.0"],
            ["LD 1", "ST %Q0.1"],
        ], tm3dq16t=True)
        vm, writes = self.observe(program, {0: True}, fault="%Q1.1", prefix=({0: False},))
        self.assertEqual(writes, [("%Q1.0", True), ("%Q0.0", True)])
        raw_expansion = sum(int(bit) << pin for pin, bit in enumerate(vm.outputs[16:]))
        self.assertEqual(raw_expansion, 0xA5A5)
        self.assertEqual(set(vm.indeterminate_bits), {f"%Q1.{pin}" for pin in range(1, 16)})

        report = analyze(program)
        self.assertEqual([
            (d["code"], d["resource"], d["certainty"]) for d in report["diagnostics"]
        ], [("integer_zero_divisor", "%MW20", "potential")])
        self.assertEqual(report["coverage"]["status"], "complete", report["coverage"])

    def test_poisoned_dividend_propagates_without_second_zero_error(self):
        program = Program([
            ["LD 1", "[%MW22:=0]"],
            ["LD 1", "[%MW20:=12 / %MW22]"],
            ["LD 1", "R %S18"],
            ["LD 1", "[%MW21:=%MW20 / %MW22]"],
            ["LD %S18", "ST %Q0.0"],
            ["LD [%MW21=0]", "S %Q0.0"],
        ])
        vm, writes = self.observe(program, {}, fault="[%MW21=0]")
        self.assertEqual(writes, [("%Q0.0", False)])
        self.assertFalse(vm.arithmetic.overflow)
        self.assertEqual(vm.indeterminate.words[21], (65535, "integer division by zero"))

        report = analyze(program, native=True)
        self.assertEqual([
            (d["code"], d["resource"], d["certainty"]) for d in report["diagnostics"]
        ], [("integer_zero_divisor", "%MW20", "guaranteed")])
        self.assertEqual(report["coverage"]["status"], "complete", report["coverage"])

    def test_negative_integer_square_root_poisons_bit_and_word_reads(self):
        for guarded_positive in (False, True):
            for contact in ("%MW21:X0", "[%MW21=3]"):
                with self.subTest(guarded_positive=guarded_positive, contact=contact):
                    inputs = [["LD 1", "[%MW20:=-9]"]]
                    if guarded_positive:
                        inputs.append(["LD %I0.0", "[%MW20:=9]"])
                    program = Program([
                        *inputs,
                        ["LD 1", "[%MW21:=155]"],
                        ["LD 1", "[%MW21:=SQRT(%MW20)]"],
                        ["LD 1", "ST %Q0.0"],
                        ["LDN %I0.0" if guarded_positive else "LD 1", f"AND {contact}", "S %Q0.0"],
                        ["LD 1", "ST %Q0.1"],
                    ])
                    vm, writes = self.observe(
                        program, {0: False}, fault=contact, reason="negative integer square root",
                    )
                    self.assertEqual(writes, [("%Q0.0", True)])
                    self.assertEqual(vm.words[21], 155)
                    self.assertEqual(vm.indeterminate.words[21], (65535, "negative integer square root"))
                    self.assertTrue(vm.arithmetic.overflow)

                    if guarded_positive:
                        vm, writes = self.observe(program, {0: True}, fault=None)
                        self.assertEqual(writes, [("%Q0.0", True), ("%Q0.1", True)])
                        self.assertEqual(vm.words[21], 3)
                        self.assertNotIn(21, vm.indeterminate.words)
                        self.assertFalse(vm.arithmetic.overflow)

                    report = analyze(program)
                    self.assertEqual(len(report["diagnostics"]), 1, report["diagnostics"])
                    finding, = report["diagnostics"]
                    certainty = "potential" if guarded_positive else "guaranteed"
                    self.assertEqual((finding["code"], finding["resource"], finding["certainty"]),
                                     ("integer_negative_square_root", "%MW21", certainty))
                    self.assertEqual(finding["locations"], [{"rung": len(inputs) + 2, "instruction": 2}])
                    self.assertEqual(report["coverage"]["status"], "complete", report["coverage"])
