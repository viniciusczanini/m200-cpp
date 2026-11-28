"""Copy elimination must preserve live aliases, evaluation order and CFG."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

from m200.check import check_source
from m200.frontend import compile_source
from m200.il import Machine, validate
from m200.lower import Lowerer
from m200.model import CompileError, Program, SubroutineDefinition, Timer
from m200.native import run_native
from m200.numeric import literal
from m200.proof_replay import replay_proof
from m200.reverse import to_cpp
from m200.project import write_project, load_project
from m200.scalar_numeric import Indeterminate
from m200.series_proof import Proof, prove_series


class CopyFusionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)

    def compile(self, body):
        self.source = self.work / "source.cpp"
        self.source.write_text("#include <plc.hpp>\n" + body)
        return compile_source(self.source)

    def rows(self, p, frames):
        m = Machine(p)
        return [m.step(f.get("inputs", {})) for f in frames]

    def test_large_copy_chain_emits_a_small_observably_correct_program(self):
        body = (
            "void scan(){plc::i16 a0=1;"
            + "".join(f"plc::i16 a{i}=a{i - 1};" for i in range(1, 6001))
            + "plc::output(0,a6000==1);}"
        )
        p = self.compile(body)
        self.assertEqual(self.rows(p, [{}])[0][0], True)
        self.assertLess(sum(map(len, p.rungs)), 10000)
        self.assertEqual(run_native(self.source, [{}]), self.rows(p, [{}]))

    def test_numeric_value_with_future_uses_survives_copy_and_guarded_overwrite(self):
        p = self.compile("""void scan(){plc::i16 b=plc::add_i16(plc::read_word(0),1);
plc::i16 a=b;if(plc::input(0)){a=7;}plc::output(0,b==1);
plc::output(1,a==1);plc::output(2,a==7);plc::write_word(0,b);}""")
        frames = [{}, {"inputs": {0: True}}, {}]
        got = self.rows(p, frames)
        self.assertEqual([r[:3] for r in got], [[1, 1, 0], [0, 0, 1], [0, 0, 0]])
        self.assertEqual(run_native(self.source, frames), got)

    def test_short_circuit_guard_feeds_word_write_without_skipping_faults(self):
        lower = Lowerer(reserved_words={20, 21})
        guard = lower.bit("guard")
        lower.rung("LD %I0.0", "AND [%MW20>0]", "ST " + guard)
        lower.rung("LD " + guard, "[%MW21:=7]")
        lower.program.metadata["rung_origins"] = [
            {"file": "source.cpp", "line": 7, "column": 5},
            {"file": "source.cpp", "line": 8, "column": 9},
        ]
        optimized = self.finalize(lower)
        self.assertEqual(optimized.rungs, [["LD %I0.0", "AND [%MW20>0]", "[%MW21:=7]"]])
        self.assertEqual(optimized.metadata["copy_fusion_translation_validation"]["proved"], 1)
        self.assertEqual(optimized.metadata["rung_origins"][0]["line"], 8)

        template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
        native = write_project(optimized, template, self.work / "guard.smbp")
        for program in (optimized, native):
            machine = Machine(program)
            machine.words[21] = 22
            machine.indeterminate.words[20] = (1, "unavailable sensor word")
            machine.step({0: False})
            self.assertEqual(machine.words[21], 22)
            with self.assertRaisesRegex(CompileError, "unavailable sensor word"):
                machine.step({0: True})
            self.assertEqual(machine.words[21], 22)
            machine.write_number("%MW20", 1)
            machine.step({0: True})
            self.assertEqual(machine.words[21], 7)

    def test_word_snapshot_forwards_raw_copy_and_comparison_through_timer(self):
        lower = Lowerer(reserved_words={20, 21})
        lower.program.timers[0] = Timer("TON", 30)
        snapshot = lower.word("i16").code
        lower.rung("LD 1", f"[{snapshot}:=%MW20]")
        lower.rung("LD 1", f"[%MW21:={snapshot}]")
        lower.rung("BLK %TM0", f"LD [{snapshot}=3]", "IN",
                   "OUT_BLK", "LD Q", "ST %Q0.0", "END_BLK")
        lower.rung(f"LD [{snapshot}=5]", "ST %Q0.1")
        program = self.finalize(lower)
        self.assertEqual(program.rungs, [
            ["LD 1", "[%MW21:=%MW20]"],
            ["BLK %TM0", "LD [%MW20=3]", "IN", "OUT_BLK", "LD Q", "ST %Q0.0", "END_BLK"],
            ["LD [%MW20=5]", "ST %Q0.1"],
        ])
        self.assertEqual(program.metadata["word_capture_translation_validation"]["proved"], 1)
        fixture = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
        exported = write_project(program, fixture, self.work / "word-snapshot.smbp")
        for candidate in (program, exported):
            machine = Machine(candidate)
            machine.words[20:22] = [12345, 54321]
            machine.indeterminate.words[20] = (3, "previous state unavailable")
            with self.assertRaisesRegex(CompileError, "previous state unavailable"):
                machine.step()
            self.assertEqual(machine.words[21], 12345)
            self.assertEqual(machine.indeterminate.words[21], (3, "previous state unavailable"))
            machine.write_number("%MW20", 3)
            self.assertFalse(machine.step(dt_ms=30)[0])
            self.assertTrue(machine.step()[0])

    def test_word_snapshot_keeps_value_before_an_overlapping_double_word_write(self):
        lower = Lowerer(reserved_words={19, 20})
        snapshot = lower.word("i16").code
        lower.rung("LD 1", f"[{snapshot}:=%MW20]")
        lower.rung("LD %I0.0", "[%MD19:=196608]")
        lower.rung(f"LD [{snapshot}=5]", "ST %Q0.0")
        program = self.finalize(lower)
        self.assertEqual(len(program.rungs), 3)
        checks = program.metadata["word_capture_translation_validation"]
        self.assertEqual(checks["disproved"], 1)
        self.assertIn("witness", checks["counterexamples"][0])
        machine = Machine(program)
        machine.words[20] = 5
        self.assertTrue(machine.step({0: True})[0])
        self.assertEqual(machine.words[20], 3)

    def test_precomputing_embedded_inputs_does_not_skip_an_earlier_word_comparison(self):
        lower = Lowerer(reserved_words={20, 21})
        comparison, contact = lower.bit(), lower.bit()
        lower.rung("LD [%MW20>0]", "ST " + comparison)
        lower.rung("LD %I0.0", "AND %I0.1", "STN " + contact)
        lower.rung("LD " + comparison, "AND " + contact, "[%MW21:=7]")
        program = self.finalize(lower)
        self.assertEqual(program.rungs, [
            ["LD %I0.0", "AND %I0.1", "STN %M0"],
            ["LD [%MW20>0]", "AND %M0", "[%MW21:=7]"],
        ])
        self.assertEqual(program.metadata["branch_fusion_translation_validation"]["rungs_removed"], 1)
        fixture = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
        exported = write_project(program, fixture, self.work / "word-guard.smbp")
        for candidate in (program, exported):
            machine = Machine(candidate)
            machine.indeterminate.words[20] = (1, "state word unavailable")
            machine.words[21] = 42
            with self.assertRaisesRegex(CompileError, "state word unavailable"):
                machine.step({0: True, 1: True})
            self.assertEqual(machine.words[21], 42)
            machine.write_number("%MW20", 1)
            machine.step({0: True, 1: True})
            self.assertEqual(machine.words[21], 42)
            machine.step({0: True})
            self.assertEqual(machine.words[21], 7)

    def test_parallel_input_guard_and_word_operation_emit_one_rung(self):
        lower = Lowerer(reserved_words={20, 21})
        previous = lower.bit("previous")
        interrupt = lower.bit("interrupt")
        lower.rung("LD [%MW20=1]", "ST " + previous)
        lower.rung("LD %I0.2", "AND %I0.0", "ANDN %I0.1", "STN " + interrupt)
        lower.rung("LD " + previous, "AND " + interrupt, "[%MW21:=3]")
        lower.program.metadata["rung_origins"] = [
            {"line": 1, "instruction_origins": [{"line": 11}, {"line": 12}]},
            {"line": 2, "instruction_origins": [{"line": line} for line in (20, 21, 22, 23)]},
            {"line": 3, "instruction_origins": [{"line": line} for line in (30, 31, 32)]},
        ]
        program = self.finalize(lower)
        expected = [["LD [%MW20=1]", "AND( %I0.1", "ORN %I0.2", "ORN %I0.0", ")", "[%MW21:=3]"]]
        self.assertEqual(program.rungs, expected)
        origin, = program.metadata["rung_origins"]
        self.assertEqual(origin["line"], 3)
        self.assertEqual([location["line"] for location in origin["instruction_origins"]], [11, 22, 20, 21, 23, 32])
        template = Path(__file__).parent / "fixtures/official_tm200ce40t_memory.smbp"
        exported = write_project(program, template, self.work / "parallel-word.smbp")
        self.assertEqual(exported.rungs, expected)
        for instance in (program, exported):
            machine = Machine(instance)
            for previous in (0, 1):
                for mask in range(8):
                    machine.words[20:22] = [previous, 25]
                    inputs = {index: bool(mask & (1 << index)) for index in range(3)}
                    machine.step(inputs)
                    expected_word = 3 if previous == 1 and mask != 5 else 25
                    self.assertEqual(machine.words[21], expected_word)
            machine.indeterminate.words[20] = (1, "phase unavailable")
            machine.words[21] = 25
            with self.assertRaisesRegex(CompileError, "phase unavailable"):
                machine.step({0: True, 2: True})
            self.assertEqual(machine.words[21], 25)

    def test_parallel_word_guard_keeps_scalar_emission_when_proof_is_inconclusive(self):
        lower = Lowerer(reserved_words={20, 21})
        interrupt = lower.bit("interrupt")
        lower.rung("LD %I0.2", "AND %I0.0", "ANDN %I0.1", "STN " + interrupt)
        lower.rung("LD [%MW20=1]", "AND " + interrupt, "[%MW21:=3]")
        with patch("m200.copy_fusion.prove_series", return_value=Proof("inconclusive", "test limit")):
            program = self.finalize(lower)
        self.assertEqual(len(program.rungs), 2)
        self.assertEqual(program.metadata["copy_fusion_translation_validation"]["inconclusive"], 1)

    def test_complementary_branches_emit_one_native_xor(self):
        lower = Lowerer()
        captured, left, right, result = (lower.bit() for _ in range(4))
        lower.rung("LD %I0.0", "ST " + captured)
        lower.rung("LD " + captured, "ANDN %I0.1", "ST " + left)
        lower.rung("LDN " + captured, "AND %I0.1", "ST " + right)
        lower.rung("LDN " + left, "ANDN " + right, "STN " + result)
        lower.rung("LD " + result, "ST %Q0.0")
        lower.program.metadata["rung_origins"] = [{"line": 5}] * 4 + [{"line": 6}]
        program = self.finalize(lower)
        self.assertEqual(program.rungs[0][:2], ["LD %I0.0", "XOR %I0.1"])
        self.assertLessEqual(len(program.rungs), 2)
        template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
        destination = self.work / "xor.smbp"
        write_project(program, template, destination)
        imported = load_project(destination)
        self.assertEqual(imported.rungs, program.rungs)
        graph = ElementTree.parse(destination)
        contact, = [
            node for node in graph.iter("LadderEntity") if node.findtext("ElementType") == "Xor"
        ]
        self.assertEqual(
            tuple(contact.findtext(field) for field in ("Descriptor", "Row", "Column", "ChosenConnection")),
            ("%I0.1", "0", "1", "Left, Right"),
        )
        contact.find("ElementType").text = "NormalContact"
        graph.write(destination, encoding="utf-8")
        with self.assertRaisesRegex(CompileError, "IL and Ladder graphics do not agree"):
            load_project(destination)
        frames = [{"inputs": {0: a, 1: b}} for a, b in
                  ((True, False), (False, False), (False, True), (True, True))]
        for candidate in (program, imported):
            self.assertEqual(
                [row[0] for row in self.rows(candidate, frames)], [True, False, True, False],
            )

    def test_complementary_branches_retain_the_old_result_if_a_read_can_abort(self):
        lower = Lowerer()
        left, right, result = (lower.bit() for _ in range(3))
        lower.rung("LD %I0.0", "ANDN %Q0.1", "ST " + left)
        lower.rung("LDN %I0.0", "AND %Q0.1", "ST " + right)
        lower.rung("LDN " + left, "ANDN " + right, "STN " + result)
        lower.rung("LD " + result, "ST %Q0.0")
        lower.program.metadata["rung_origins"] = [{"line": 5}] * 3 + [{"line": 6}]
        program = self.finalize(lower)
        self.assertEqual(len(program.rungs), 4)
        checks = program.metadata["branch_fusion_translation_validation"]
        self.assertEqual(checks["disproved"], 1)
        witness = checks["counterexamples"][0]["witness"]
        self.assertEqual(witness["original"]["fault"], "%Q0.1")
        self.assertEqual(witness["candidate"]["fault"], "%Q0.1")
        self.assertNotEqual(witness["original"]["bits"][result], witness["candidate"]["bits"][result])

    def test_proved_else_guard_does_not_skip_other_branch_comparison(self):
        lower = Lowerer(reserved_words={20})
        busy = lower.bit(persistent=True)
        inverse, gate, decision = (lower.bit() for _ in range(3))
        lower.rung("LD %I0.1", "ST " + busy)
        lower.rung("LDN " + busy, "ST " + inverse)
        lower.rung("LD %I0.0", "AND [%MW20>0]", "ST " + gate)
        lower.rung("LD " + inverse, "AND " + gate, "ST " + decision)
        lower.rung("LD " + decision, "R %Q0.0")
        lower.program.metadata["rung_origins"] = [{"line": i} for i in range(1, 6)]
        optimized = self.finalize(lower)
        self.assertEqual(optimized.rungs, [
            ["LD %I0.1", "ST %M0"],
            ["LD %I0.0", "AND [%MW20>0]", "ANDN %M0", "R %Q0.0"],
        ])
        self.assertEqual(optimized.metadata["rung_origins"][-1]["line"], 5)
        machine = Machine(optimized)
        machine.outputs[0] = True
        machine.indeterminate.words[20] = (1, "feedback unavailable")
        self.assertTrue(machine.step({0: False, 1: True})[0])
        with self.assertRaisesRegex(CompileError, "feedback unavailable"):
            machine.step({0: True, 1: True})
        machine.write_number("%MW20", 1)
        self.assertTrue(machine.step({0: True, 1: True})[0])
        self.assertFalse(machine.step({0: True, 1: False})[0])

    def test_faulting_numeric_arithmetic_keeps_original_write_path(self):
        optimized = self.compile("void scan(){plc::write_word(10,plc::div_i16(1,0));}")
        reference = compile_source(self.source, optimize=False)
        for program in (reference, optimized):
            machine = Machine(program)
            machine.words[0] = 100
            machine.words[10] = 4660
            machine.step()
            self.assertEqual(machine.words[10], 100)
            self.assertEqual(machine.indeterminate.words[10], (65535, "integer division by zero"))
            self.assertTrue(machine.arithmetic.overflow)
        proof = optimized.metadata["numeric_copy_translation_validation"]
        self.assertGreater(proof["disproved"], 0)
        self.assertEqual(proof["counterexamples"][0]["reason"], "final word image changes")

    def test_repeated_word_masks_merge_in_cpp_without_discarding_unknown_data(self):
        operations = (("and", "AND", 63, 48, 48), ("or", "OR", 48, 15, 63),
                      ("xor", "XOR", 63, 15, 48))
        for operation, opcode, first, second, merged in operations:
            with self.subTest(operation=operation):
                program = self.compile(f"""void scan() {{
    if (plc::input(0)) {{
        plc::write_word(20, 85);
        plc::write_word(22, plc::{operation}_i16(
            plc::{operation}_i16(plc::read_word(20), {first}), {second}));
    }}
}}""")
                self.assertIn(["LD %I0.0", f"[%MW22:=%MW20 {opcode} {merged}]"], program.rungs)
                self.assertEqual(program.metadata["word_mask_translation_validation"]["proved"], 1)

                without_seed = self.compile(f"""void scan() {{
    if (plc::input(0)) {{
        plc::write_word(22, plc::{operation}_i16(
            plc::{operation}_i16(plc::read_word(20), {first}), {second}));
    }}
}}""")
                temporary_store = [line for row in without_seed.rungs for line in row if f" {opcode} {merged}]" in line]
                self.assertEqual(len(temporary_store), 1)
                self.assertNotIn("%MW22:=", temporary_store[0])
                witness = without_seed.metadata["numeric_copy_translation_validation"]["counterexamples"][0]
                self.assertEqual(replay_proof(witness)["status"], "counterexample_reproduced")

    def test_source_rotation_removes_the_copy_with_a_private_guard(self):
        program = self.compile("""void scan() {
    if (plc::input(0)) {
        plc::write_dword(20, -2147483648);
        plc::write_dword(22, plc::rol_i32(plc::read_dword(20), 1));
    }
    plc::output(0, plc::system(17));
}""")
        self.assertIn(["LD %I0.0", "[%MD22:=ROL(%MD20,1)]"], program.rungs)
        self.assertEqual(program.metadata["contextual_numeric_copy_translation_validation"]["proved"], 1)
        self.assertEqual(self.rows(program, [{"inputs": {0: True}}, {}])[0][0], True)

    def test_shift_copy_fusion_requires_a_defined_source(self):
        for seed in (False, True):
            with self.subTest(defined=seed):
                lower = Lowerer(reserved_words={20, 21, 22, 23})
                scratch = lower.word("i32").code
                if seed:
                    lower.rung("LD %I0.0", "[%MD20:=-2147483648]")
                lower.rung("LD %I0.0", f"[{scratch}:=ROL(%MD20,1)]")
                lower.rung("LD %I0.0", f"[%MD22:={scratch}]")
                lower.rung("LD %S17", "ST %Q0.0")
                program = self.finalize(lower)
                self.assertEqual(program.metadata["numeric_copy_translation_validation"]["disproved"], 1)
                if seed:
                    self.assertEqual(program.rungs[1], ["LD %I0.0", "[%MD22:=ROL(%MD20,1)]"])
                    self.assertEqual(program.metadata["contextual_numeric_copy_translation_validation"]["proved"], 1)
                else:
                    witness = program.metadata["numeric_copy_translation_validation"]["counterexamples"][0]
                    self.assertEqual(replay_proof(witness)["status"], "counterexample_reproduced")
                vm = Machine(program)
                vm.words[22:24] = [0x1234, 0x5678]
                vm.indeterminate.words[21] = (1, "stale high word")
                self.assertFalse(vm.step({0: False})[0])
                self.assertEqual(vm.words[22:24], [0x1234, 0x5678])
                self.assertEqual(vm.step({0: True})[0], seed)
                if seed:
                    self.assertEqual(vm.words[22:24], [1, 0])
                    self.assertFalse(vm.indeterminate.words)
                else:
                    self.assertEqual(vm.words[22:24], [0, 0])
                    self.assertEqual(vm.indeterminate.words[23], (65535, "stale high word"))
                    vm.arithmetic.carry = True
                    self.assertTrue(vm.step({0: True})[0])

    def test_guarded_division_by_zero_keeps_exact_taken_and_skipped_effects(self):
        lower = Lowerer(reserved_words={20, 21, 22})
        guard = lower.bit("guard")
        lower.rung("LD %I0.0", "AND [%MW20>0]", "ST " + guard)
        lower.rung("LD " + guard, "[%MW21:=%MW22 / 0]")
        program = self.finalize(lower)
        self.assertEqual(program.rungs, [["LD %I0.0", "AND [%MW20>0]", "[%MW21:=%MW22 / 0]"]])
        self.assertEqual(program.metadata["copy_fusion_translation_validation"]["proved"], 1)
        vm = Machine(program)
        vm.words[20:23] = [1, 123, 456]
        vm.step({0: False})
        self.assertFalse(vm.arithmetic.overflow)
        self.assertNotIn(21, vm.indeterminate.words)
        vm.step({0: True})
        self.assertTrue(vm.arithmetic.overflow)
        self.assertEqual(vm.words[21], 123)
        self.assertEqual(vm.indeterminate.words[21], (65535, "integer division by zero"))
        vm.arithmetic.overflow = False
        vm.indeterminate.words[22] = (1, "unavailable dividend")
        vm.step({0: True})
        self.assertFalse(vm.arithmetic.overflow)
        self.assertEqual(vm.words[21], 123)
        self.assertEqual(vm.indeterminate.words[21], (65535, "unavailable dividend"))

    def test_proved_guarded_numeric_copy_preserves_dirty_cells_and_indeterminate_masks(self):
        lower = Lowerer(reserved_words=range(8))
        temporary = lower.word("i32").code
        lower.rung("LD %I0.0", f"[{temporary}:=%MD2]")
        lower.rung("LD %I0.0", f"[%MD4:={temporary}]")
        optimized = self.finalize(lower)
        self.assertEqual(optimized.rungs, [["LD %I0.0", "[%MD4:=%MD2]"]])
        self.assertEqual(optimized.metadata["numeric_copy_translation_validation"]["proved"], 1)
        machine = Machine(optimized)
        machine.words[2:6] = [0x0123, 0x4567, 0xAAAA, 0xBBBB]
        machine.indeterminate.words[3] = (0x0004, "unavailable bit")
        machine.step({0: False})
        self.assertEqual(machine.words[4:6], [0xAAAA, 0xBBBB])
        machine.step({0: True})
        self.assertEqual(machine.words[4:6], [0x0123, 0x4567])
        self.assertEqual(machine.indeterminate.words[5], (0x0004, "unavailable bit"))

    def test_initialization_in_the_same_scan_can_prove_counter_storage_fusion(self):
        for same_guard in (True, False):
            with self.subTest(same_guard=same_guard):
                lower = Lowerer(reserved_words={20, 21})
                temporary = lower.word("i16").code
                lower.rung("LD %I0.0" if same_guard else "LD %I0.1", "[%MW20:=32767]")
                lower.rung("LD %I0.2", "ST %Q0.2")
                lower.rung("LD %I0.0", f"[{temporary}:=%MW20 + 1]")
                lower.rung("LD %I0.0", f"[%MW21:={temporary}]")
                lower.rung("LD %S18", "ST %Q0.0")
                optimized = self.finalize(lower)
                proof = optimized.metadata.get("contextual_numeric_copy_translation_validation", {})
                self.assertEqual(proof.get("proved", 0), int(same_guard))
                if same_guard:
                    self.assertEqual(optimized.rungs[2], ["LD %I0.0", "[%MW21:=%MW20 + 1]"])
                    self.assertEqual(len(optimized.rungs), 4)
                else:
                    self.assertEqual(proof["disproved"], 1)
                    self.assertEqual(len(optimized.rungs), 5)
                machine = Machine(optimized)
                machine.words[21] = 88
                machine.indeterminate.words[20] = (1, "invalid input word")
                self.assertFalse(machine.step({})[0])
                self.assertEqual(machine.words[21], 88)
                self.assertEqual(machine.step({0: True})[0], same_guard)
                if same_guard:
                    self.assertEqual(machine.words[21], 32768)
                    self.assertNotIn(21, machine.indeterminate.words)
                else:
                    self.assertEqual(machine.words[21], 0)
                    self.assertEqual(machine.indeterminate.words[21], (65535, "invalid input word"))

    def test_defined_subtraction_fuses_with_its_destination_copy(self):
        program = self.compile("""void scan() {
    if (plc::input(0)) {
        plc::write_word(20, -32768);
        plc::i16 next = plc::sub_i16(plc::read_word(20), 1);
        plc::write_word(21, next);
    }
    plc::output(0, plc::system(18));
}""")
        proof = program.metadata.get("contextual_numeric_copy_translation_validation", {})
        self.assertGreater(proof.get("proved", 0), 0)
        self.assertIn(["LD %I0.0", "[%MW21:=%MW20 - 1]"], program.rungs)
        template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
        exported = write_project(program, template, self.work / "subtraction.smbp")
        machine = Machine(exported)
        machine.words[21] = 88
        machine.indeterminate.words[20] = (1, "unknown before the scan")
        self.assertFalse(machine.step({0: False})[0])
        self.assertEqual(machine.words[21], 88)
        self.assertTrue(machine.step({0: True})[0])
        self.assertEqual(machine.words[21], 32767)
        self.assertNotIn(21, machine.indeterminate.words)

    def test_indeterminate_subtraction_keeps_the_intermediate_backing_word(self):
        for operands, expression in (
            ("plc::read_word(20), 1", "%MW20 - 1"),
            ("1, plc::read_word(20)", "1 - %MW20"),
        ):
            with self.subTest(expression=expression):
                program = self.compile("""void scan() {
    if (plc::input(0)) {
        plc::write_word(21, plc::sub_i16(OPERANDS));
    }
    plc::output(0, plc::system(18));
}""".replace("OPERANDS", operands))
                proof = program.metadata["numeric_copy_translation_validation"]
                self.assertEqual(proof.get("disproved", 0), 1)
                self.assertFalse(any(f"[%MW21:={expression}]" in rung for rung in program.rungs))
                machine = Machine(program)
                machine.words[21] = 88
                machine.indeterminate.words[20] = (1, "unavailable word")
                self.assertFalse(machine.step({0: True})[0])
                self.assertEqual(machine.words[21], 0)
                self.assertEqual(machine.indeterminate.words[21], (65535, "unavailable word"))

    def test_literal_minus_defined_storage_fuses_with_its_destination_copy(self):
        program = self.compile("""void scan() {
    plc::write_word(20, -32768);
    if (plc::input(1)) plc::write_word(20, 1);
    if (plc::input(0)) {
        plc::i16 next = plc::sub_i16(1, plc::read_word(20));
        plc::write_word(21, next);
    }
    plc::output(0, plc::system(18));
}""")
        proof = program.metadata.get("contextual_numeric_copy_translation_validation", {})
        self.assertGreater(proof.get("proved", 0), 0)
        self.assertIn(["LD %I0.0", "[%MW21:=1 - %MW20]"], program.rungs)

        template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
        exported = write_project(program, template, self.work / "literal-minus-word.smbp")
        for inputs, word, overflow in (({}, 88, False), ({0: True}, 32769, True),
                                        ({0: True, 1: True}, 0, False)):
            with self.subTest(inputs=inputs):
                machine = Machine(exported)
                machine.words[21] = 88
                machine.indeterminate.words[20] = (1, "unknown before the scan")
                self.assertEqual(machine.step(inputs)[0], overflow)
                self.assertEqual(machine.words[21], word)

    def test_clear_overflow_between_seed_and_subtraction_preserves_copy_fusion(self):
        program = self.compile("""void scan() {
    plc::write_word(20, -32768);
    plc::clear_arithmetic_error();
    if (plc::input(0)) {
        plc::i16 next = plc::sub_i16(plc::read_word(20), 1);
        plc::write_word(21, next);
    }
    plc::output(0, plc::system(18));
}""")
        proof = program.metadata.get("contextual_numeric_copy_translation_validation", {})
        self.assertGreater(proof.get("proved", 0), 0)
        clear = program.rungs.index(["LD 1", "R %S18"])
        self.assertEqual(program.rungs[clear + 1], ["LD %I0.0", "[%MW21:=%MW20 - 1]"])

        template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
        exported = write_project(program, template, self.work / "clear-overflow.smbp")
        machine = Machine(exported)
        machine.words[21] = 88
        machine.arithmetic.overflow = True
        self.assertFalse(machine.step({0: False})[0])
        self.assertEqual(machine.words[21], 88)
        self.assertTrue(machine.step({0: True})[0])
        self.assertEqual(machine.words[21], 32767)
        self.assertFalse(machine.step({0: False})[0])

    def test_counter_uses_a_prior_guard_read_only_when_every_update_path_observes_it(self):
        template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
        fused = "[%MW53:=%MW53 + 1]"
        for operator in ("&&", "||"):
            with self.subTest(operator=operator):
                program = self.compile("""void scan() {
    if (plc::input(0) OP plc::read_word(53) < 32767) {
        plc::write_word(53, plc::add_i16(plc::read_word(53), 1));
    }
    plc::output(0, plc::system(18));
}""".replace(" OP ", f" {operator} "))
                candidate = write_project(program, template, self.work / "counter-guard.smbp")
                direct = any(fused in row for row in candidate.rungs)
                self.assertEqual(direct, operator == "&&")
                checks = program.metadata["contextual_numeric_copy_translation_validation"]
                machine = Machine(candidate)
                machine.words[53] = 32767
                if operator == "&&":
                    self.assertGreaterEqual(checks["proved"], 1)
                    self.assertFalse(machine.step({0: True})[0])
                    self.assertEqual(machine.words[53], 32767)
                    machine.words[53] = 123
                    machine.indeterminate.words[53] = (1, "unavailable count")
                    self.assertFalse(machine.step({0: False})[0])
                    self.assertEqual(machine.words[53], 123)
                    with self.assertRaisesRegex(CompileError, "unavailable count"):
                        machine.step({0: True})
                else:
                    self.assertGreaterEqual(checks["disproved"], 1)
                    witness = checks["counterexamples"][0]
                    replay = replay_proof(witness)
                    self.assertEqual(replay["status"], "counterexample_reproduced")
                    self.assertNotEqual(replay["observations"]["original"]["raw_words"]["%MW53"],
                                        replay["observations"]["candidate"]["raw_words"]["%MW53"])

    def test_addition_fuses_only_when_both_words_are_defined_on_the_taken_path(self):
        for right_is_defined in (False, True):
            with self.subTest(right_is_defined=right_is_defined):
                right_seed = "plc::write_word(22, 1);" if right_is_defined else ""
                program = self.compile("""void scan() {
    plc::write_word(20, 32767);
    if (plc::input(0)) {
        RIGHT_SEED
        plc::i16 sum = plc::add_i16(plc::read_word(20), plc::read_word(22));
        plc::write_word(24, sum);
    }
    plc::output(0, plc::system(18));
}""".replace("RIGHT_SEED", right_seed))
                fused = ["LD %I0.0", "[%MW24:=%MW20 + %MW22]"]
                self.assertEqual(fused in program.rungs, right_is_defined)
                template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
                destination = self.work / f"sum-{right_is_defined}.smbp"
                exported = write_project(program, template, destination)
                vm = Machine(exported)
                vm.words[24] = 88
                vm.indeterminate.words[22] = (1, "unavailable addend")
                self.assertFalse(vm.step({0: False})[0])
                self.assertEqual(vm.words[24], 88)
                self.assertEqual(vm.step({0: True})[0], right_is_defined)
                if right_is_defined:
                    self.assertEqual(vm.words[24], 32768)
                    self.assertNotIn(24, vm.indeterminate.words)
                else:
                    self.assertEqual(vm.words[24], 0)
                    self.assertEqual(vm.indeterminate.words[24], (65535, "unavailable addend"))

    def test_dword_increment_fuses_after_an_earlier_unconditional_definition(self):
        lower = Lowerer(reserved_words=range(20, 24))
        temporary = lower.word("i32").code
        lower.rung("LD 1", "[%MD20:=9]")
        lower.rung("LD %I0.1", "[%MD20:=2147483647]")
        lower.rung("LD %I0.0", f"[{temporary}:=%MD20 + 1]")
        lower.rung("LD %I0.0", f"[%MD22:={temporary}]")
        lower.rung("LD %S18", "ST %Q0.0")
        program = self.finalize(lower)
        self.assertEqual(program.rungs[2], ["LD %I0.0", "[%MD22:=%MD20 + 1]"])
        context = program.metadata["contextual_numeric_copy_translation_validation"]
        self.assertEqual(context["proved"], 1)
        self.assertEqual(sum(context.get(status, 0) for status in ("disproved", "inconclusive")), 1)
        template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
        exported = write_project(program, template, self.work / "dword-increment.smbp")
        for candidate in (program, exported):
            for inputs, words, overflow in (
                ({1: True}, [3, 7], False),
                ({0: True}, [10, 0], False),
                ({0: True, 1: True}, [0, 32768], True),
            ):
                with self.subTest(inputs=inputs, exported=candidate is exported):
                    machine = Machine(candidate)
                    machine.words[22:24] = [3, 7]
                    self.assertEqual(machine.step(inputs)[0], overflow)
                    self.assertEqual(machine.words[22:24], words)

    def test_serial_counter_rung_keeps_both_raw_writes_in_the_exported_ladder(self):
        lower = Lowerer(reserved_words={20})
        temporary = lower.word("i16").code
        lower.rung("LD %I0.0", f"[{temporary}:=%MW20 + 1]")
        lower.rung("LD %I0.0", f"[%MW20:={temporary}]")
        program = self.finalize(lower)
        expected = [["LD %I0.0", "OPER [%MW0:=%MW20 + 1]", "[%MW20:=%MW0]"]]
        self.assertEqual(program.rungs, expected)
        self.assertEqual(program.metadata["serial_word_increment_translation_validation"]["proved"], 1)
        template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
        exported = write_project(program, template, self.work / "increment.smbp")
        self.assertEqual(exported.rungs, expected)
        for candidate in (program, exported):
            machine = Machine(candidate)
            machine.words[0], machine.words[20] = 777, 123
            machine.indeterminate.words[20] = (1, "counter input unavailable")
            machine.step()
            self.assertEqual(machine.words[20], 123)
            machine.step({0: True})
            self.assertEqual(machine.words[20], 777)
            self.assertEqual(machine.indeterminate.words[20], (65535, "counter input unavailable"))
            machine.write_number("%MW20", 32767)
            machine.step({0: True})
            self.assertEqual(machine.words[20], 32768)
            self.assertTrue(machine.arithmetic.overflow)

    def test_public_counter_cannot_be_fused_after_a_reachable_division_fault(self):
        program = self.compile("""void scan() {
    if (plc::input(0)) { plc::write_word(53, 7); }
    if (plc::input(1)) { plc::div_word(53, 1, plc::read_word(54)); }
    if (plc::input(2)) { plc::write_word(53, plc::add_i16(plc::read_word(53), 1)); }
}""")
        baseline = compile_source(self.source, optimize=False, share_temporaries=False)
        template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
        exported = write_project(program, template, self.work / "public-counter.smbp")
        # This is the proposed in-place ADD with only the public word.
        in_place = Program([
            ["LD %I0.0", "[%MW53:=7]"],
            ["LD %I0.1", "[%MW53:=1 / %MW54]"],
            ["LD %I0.2", "[%MW53:=%MW53 + 1]"],
        ])

        def trace(candidate):
            machine = Machine(candidate)
            observations = []
            for inputs in ({0: True, 2: True}, {0: True}, {1: True}, {2: True}):
                machine.step(inputs)
                observations.append((machine.words[53], machine.indeterminate.words.get(53)))
            return observations

        unknown = (65535, "integer division by zero")
        expected = [(8, None), (7, None), (7, unknown), (8, unknown)]
        for candidate in (baseline, program, exported):
            self.assertEqual(trace(candidate), expected)
        self.assertEqual(trace(in_place), [*expected[:-1], (7, unknown)])

    def test_serial_counter_drops_the_redundant_two_contact_latch(self):
        lower = Lowerer(reserved={0, 1}, reserved_words={20})
        guard = lower.bit("enable")
        temporary = lower.word("i16").code
        lower.rung("LD %M0", "ANDN %M1", "ST " + guard)
        lower.rung("LD " + guard, f"[{temporary}:=%MW20 + 1]")
        lower.rung("LD " + guard, f"[%MW20:={temporary}]")
        lower.program.metadata["rung_origins"] = [{"line": 3}, {"line": 4}, {"line": 4}]
        program = self.finalize(lower)
        expected = [["LD %M0", "ANDN %M1", "OPER [%MW0:=%MW20 + 1]", "[%MW20:=%MW0]"]]
        self.assertEqual(program.rungs, expected)
        self.assertEqual(program.metadata["rung_origins"][0]["line"], 4)
        template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
        exported = write_project(program, template, self.work / "counter-guard.smbp")
        self.assertEqual(exported.rungs, expected)

    def test_editor_saved_serial_word_increment_stays_on_one_rung_when_reexported(self):
        fixture = Path(__file__).parent / "fixtures" / "official_tm200ce40t_serial_word_increment.smbp"
        provenance = json.loads(fixture.with_suffix(".provenance.json").read_text())
        self.assertEqual(hashlib.sha256(fixture.read_bytes()).hexdigest(), provenance["sha256"])
        program = load_project(fixture)
        index = provenance["rung_index"]
        self.assertEqual(program.rungs[index], provenance["rung"])
        exported = write_project(program, fixture, self.work / "official-increment.smbp")
        self.assertEqual(exported.rungs, program.rungs)

    def test_overlapping_numeric_copy_recovers_without_losing_neighbor_or_fault_flag(self):
        self.compile("""void scan(){
    if(plc::system(13)){
        plc::write_word(4,4660); plc::write_word(5,-21555); plc::write_word(6,0);
    }
    if(plc::input(0)){
        plc::div_word(4,1,0);
        plc::copy_dword(5,4);
        plc::write_word_bit(5,3,true);
    }
    if(plc::input(1)){plc::clear_arithmetic_error();}
    if(plc::input(2)){plc::write_word(5,17);}
    plc::output(0,plc::system(18));
    plc::output(1,plc::read_word(6)==-21555);
    plc::output(2,plc::read_word_bit(5,3));
    plc::output(3,plc::input(2) && plc::read_word(5)==17);
}""")
        frames = [{}, *({"inputs": {str(pin): True}} for pin in range(3))]
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([
            {"mask": 4, "words": {"6": 0}, "label": "known starting memory"},
            {"mask": 7, "words": {"6": -21555}, "label": "overlap with partial repair"},
            {"mask": 6, "words": {"6": -21555}, "label": "clear overflow only"},
            {"mask": 10, "words": {"5": 17, "6": -21555}, "label": "complete repair"},
        ]))
        result = check_source(self.source, frames, expect=expected, compare_unoptimized=True,
                              template=Path(__file__).parent / "fixtures/official_tm200ce40t_memory.smbp")
        self.assertTrue(result["expected_trace"])
        self.assertTrue(result["generated_smbp_vs_il"])
        self.assertTrue(result["frontend_optimization_comparison"])

    def test_boolean_redefinition_preserves_self_operands_and_old_value(self):
        p = self.compile("""void scan(){bool x=plc::input(0);bool old=x;x=x&&plc::input(1);
bool y=plc::input(0);y=y&&!y;plc::output(0,x);plc::output(1,old);plc::output(2,y);}""")
        frames = [{"inputs": {0: a, 1: b}} for a, b in [(0, 0), (1, 0), (1, 1), (0, 1)]]
        got = self.rows(p, frames)
        self.assertEqual(
            [r[:3] for r in got], [[0, 0, 0], [0, 1, 0], [1, 1, 0], [0, 0, 0]]
        )
        self.assertEqual(run_native(self.source, frames), got)

    def test_scan_entry_edge_keeps_the_last_write_from_the_previous_scan(self):
        expected = [[False, False], [False, True], [True, True], [False, False]]
        frames = [{0: False, 1: value} for value in (False, True, True, False)]
        for optimize in (False, True):
            with self.subTest(optimize=optimize):
                lower = Lowerer()
                sampled = lower.bit("edge_source")
                lower.rung("LD %I0.0", "ST " + sampled)
                lower.rung("LDR " + sampled, "ST %Q0.0")
                lower.rung("LD %I0.1", "ST " + sampled)
                lower.rung("LD " + sampled, "ST %Q0.1")
                program = lower.storage.finalize(lower.program, lower.constants, optimize=optimize)
                machine = Machine(program)
                self.assertEqual([machine.step(frame)[:2] for frame in frames], expected)

    def test_scan_entry_edge_cell_does_not_share_a_later_temporary(self):
        expected = [[False, False], [False, True], [False, True], [False, False]]
        frames = [{0: False, 1: value} for value in (False, True, True, False)]
        for optimize in (False, True):
            with self.subTest(optimize=optimize):
                lower = Lowerer()
                sampled = lower.bit("edge_source")
                temporary = lower.bit("ordinary_temporary")
                lower.rung("LD %I0.0", "ST " + sampled)
                lower.rung("LDR " + sampled, "ST %Q0.0")
                lower.rung("LD %I0.1", "ST " + temporary)
                lower.rung("LD " + temporary, "ST %Q0.1")
                program = lower.storage.finalize(lower.program, lower.constants, optimize=optimize)
                machine = Machine(program)
                self.assertEqual([machine.step(frame)[:2] for frame in frames], expected)

    def test_early_scan_end_preserves_live_state_in_the_next_scan(self):
        for end in (("END",), ("LD %I0.1", "ENDC"), ("LDN %I0.1", "ENDCN")):
            with self.subTest(end=end):
                lower = Lowerer()
                saved = lower.bit("saved")
                lower.rung("LD " + saved, "ST %Q0.0")
                lower.rung("LD %I0.0", "ST " + saved)
                lower.rung("LD " + saved, "ST %Q0.1")
                lower.rung(*end)
                lower.rung("LD 0", "ST " + saved)
                machine = Machine(self.finalize(lower))
                inputs = ({0: first, 1: second} for first, second in
                          ((False, True), (True, True), (True, False), (False, True)))
                last = [True, False] if end[0] == "END" else [False, False]
                self.assertEqual([machine.step(values)[:2] for values in inputs],
                                 [[False, False], [False, True], [True, True], last])

    def test_conditional_end_within_a_rung_does_not_kill_a_retained_value(self):
        lower = Lowerer()
        saved = lower.bit("saved")
        lower.rung("LD " + saved, "ST %Q0.0")
        lower.rung("LD %I0.0", "ST " + saved)
        lower.rung("LD " + saved, "ST %Q0.1")
        lower.rung("LD %I0.1", "ENDC", "LD 0", "ST " + saved)
        machine = Machine(self.finalize(lower))
        frames = ({0: first, 1: second} for first, second in
                  ((False, True), (True, True), (True, False), (False, True)))
        self.assertEqual([machine.step(frame)[:2] for frame in frames],
                         [[False, False], [False, True], [True, True], [False, False]])

    def test_last_subroutine_call_preserves_the_sampled_cell_for_the_next_scan(self):
        lower = Lowerer()
        sampled = lower.bit("edge_source")
        temporary = lower.bit("ordinary_temporary")
        lower.rung("LD %I0.0", "ST " + sampled)
        lower.rung("LD %I0.2", "SR0")
        lower.program.subroutines[0] = SubroutineDefinition(0, "edge_leaf", 2, [
            ["LDR " + sampled, "ST %Q0.0"],
            ["LD %I0.1", "ST " + temporary],
            ["LD " + temporary, "ST %Q0.1"],
        ])
        machine = Machine(self.finalize(lower))
        frames = ({0: False, 1: value, 2: True} for value in (False, True, True, False))
        self.assertEqual([machine.step(frame)[:2] for frame in frames],
                         [[False, False], [False, True], [False, True], [False, False]])

    def test_simple_boolean_copy_fusion_requires_a_proof(self):
        for stop in (False, True):
            lower = Lowerer()
            temporary = lower.bit("saved")
            lower.rung("LD %I0.0", "ST " + temporary)
            lower.rung("LD " + temporary, "ST %Q0.0")
            if stop:
                with patch("m200.copy_fusion.prove_transfer", return_value=Proof("inconclusive", "test limit")):
                    program = self.finalize(lower)
                self.assertEqual(len(program.rungs), 2)
            else:
                program = self.finalize(lower)
                self.assertEqual(program.rungs, [["LD %I0.0", "ST %Q0.0"]])
                self.assertEqual(program.metadata["boolean_copy_transfer_validation"]["proved"], 1)

    def test_inverse_private_copy_fuses_to_a_proven_negated_coil(self):
        for accept in (False, True):
            with self.subTest(accept=accept):
                lower = Lowerer(reserved_words={0})
                temporary = lower.bit("guard_result")
                lower.rung("LD %I0.0", "AND [%MW0=0]", "ST " + temporary)
                lower.rung("LDN " + temporary, "ST %Q0.0")
                if not accept:
                    with patch("m200.copy_fusion.prove_series", return_value=Proof("inconclusive", "test limit")):
                        program = self.finalize(lower)
                    self.assertEqual(len(program.rungs), 2)
                    continue
                program = self.finalize(lower)
                expected = [["LD %I0.0", "AND [%MW0=0]", "STN %Q0.0"]]
                self.assertEqual(program.rungs, expected)
                self.assertEqual(program.metadata["copy_fusion_translation_validation"]["proved"], 1)
                fixture = Path(__file__).parent / "fixtures" / "synthetic.smbp"
                exported = write_project(program, fixture, self.work / "inverse.smbp")
                self.assertEqual(exported.rungs, expected)
                for variant in (program, exported):
                    machine = Machine(variant)
                    self.assertTrue(machine.step({0: False})[0])
                    self.assertFalse(machine.step({0: True})[0])
                    machine.indeterminate.write(0, 1, Indeterminate("test fixture"))
                    self.assertTrue(machine.step({0: False})[0])
                    with self.assertRaisesRegex(CompileError, "test fixture"):
                        machine.step({0: True})
                    self.assertTrue(machine.outputs[0])

    def test_inverse_copy_keeps_the_original_value_when_it_is_live(self):
        lower = Lowerer()
        temporary = lower.bit("shared_guard_result")
        lower.rung("LD %I0.0", "AND %I0.1", "ST " + temporary)
        lower.rung("LDN " + temporary, "ST %Q0.0")
        lower.rung("LD " + temporary, "ST %Q0.1")
        program = self.finalize(lower)
        self.assertEqual(
            [r[:2] for r in self.rows(program, [{"inputs": {0: True, 1: value}} for value in (0, 1)])],
            [[True, False], [False, True]],
        )

    def test_complementary_private_latch_and_contact_fold_into_a_series(self):
        for producer, loader, expression, expected in (
            ("STN", "LDN", ["LD %I0.0", "AND %I0.1"], [0, 0, 0, 1]),
            ("ST", "LDN", ["LDN %I0.0"], [0, 0, 1, 1]),
        ):
            with self.subTest(producer=producer, expression=expression):
                lower = Lowerer()
                guard = lower.bit("inverted_condition")
                lower.rung(*expression, producer + " " + guard)
                lower.rung(loader + " " + guard, "AND %I0.2", "ST %Q0.0")
                candidate = self.finalize(lower)
                self.assertEqual(len(candidate.rungs), 1)
                frames = [
                    {"inputs": {0: a, 1: b, 2: True}} for a, b in ((0, 0), (0, 1), (1, 0), (1, 1))
                ]
                template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_negated_coil.smbp"
                exported = write_project(candidate, template, self.work / (producer + ".smbp"))
                self.assertEqual(exported.rungs, candidate.rungs)
                self.assertEqual([row[0] for row in self.rows(exported, frames)], expected)

    def test_post_fusion_removes_an_unread_private_guard_but_keeps_faults(self):
        for source, may_fault in (("%I0.0", False), ("%Q0.0", True)):
            with self.subTest(source=source):
                lower = Lowerer(reserved_words={0})
                if may_fault:
                    lower.rung("LD 1", "[%MW0:=1 / 0]")
                    lower.rung("LD 1", "[%Q0.0:8:=%MW0]")
                read = lower.neg(source)
                lower.binary("&&", read, "%I0.1")
                data = lower.copy("%I0.2", "still_used")
                lower.assign("%Q0.8", data)
                program = self.finalize(lower)
                if may_fault:
                    with self.assertRaisesRegex(CompileError, "indeterminate integer result observed"):
                        Machine(program).step({2: True})
                else:
                    self.assertEqual(program.rungs, [["LD %I0.2", "ST %Q0.8"]])

    def test_proven_timer_input_uses_the_original_direct_contact_and_same_scan_update(self):
        lower = Lowerer()
        snapshot = lower.neg("%I0.0")
        lower.timer(0, Timer("TON", 20, 10), snapshot, capture=False)
        lower.rung("LD %TM0.Q", "ST %Q0.0")
        program = self.finalize(lower)
        expected_block = ["BLK %TM0", "LDN %I0.0", "IN", "END_BLK"]
        self.assertEqual(program.rungs[0], expected_block)
        self.assertEqual(program.metadata["boolean_copy_transfer_validation"]["proved"], 1)
        fixture = Path(__file__).parent / "fixtures" / "official_tm200ce40t_timer_10ms.smbp"
        exported = write_project(program, fixture, self.work / "direct-in.smbp")
        self.assertEqual(exported.rungs[0], expected_block)
        machine = Machine(exported)
        self.assertEqual([machine.step({0: a})[0] for a in (0, 0, 0, 1, 0)], [0, 0, 1, 0, 0])

    def test_complementary_timer_pins_can_write_the_latched_state_directly(self):
        lower = Lowerer()
        latch = lower.bit("latched", persistent=True)
        high = lower.timer(0, Timer("TON", 20, 10), "%I0.0")
        low = lower.timer(1, Timer("TON", 20, 10), "%I0.0")
        lower.program.rungs[1][1] = "LDN %I0.0"
        lower.rung("LD " + high, "S " + latch)
        lower.rung("LD " + low, "R " + latch)
        lower.rung("LD " + latch, "ST %Q0.0")
        program = self.finalize(lower)
        self.assertEqual(program.rungs[:2], [
            ["BLK %TM0", "LD %I0.0", "IN", "OUT_BLK", "LD Q", "S %M0", "END_BLK"],
            ["BLK %TM1", "LDN %I0.0", "IN", "OUT_BLK", "LD Q", "R %M0", "END_BLK"],
        ])
        self.assertEqual(program.metadata["timer_output_translation_validation"]["rungs_removed"], 2)
        fixture = Path(__file__).parent / "fixtures" / "official_tm200ce40t_timer_10ms.smbp"
        reimported = write_project(program, fixture, self.work / "timer-coils.smbp")
        for candidate in (program, reimported):
            machine = Machine(candidate)
            frames = [{"0": a} for a in (True, True, True, False, False, False)]
            self.assertEqual([machine.step(frame)[0] for frame in frames], [0, 0, 1, 1, 1, 0])

    def test_word_comparison_can_feed_a_timer_without_moving_its_fault(self):
        lower = Lowerer(reserved_words={20})
        gate = lower.bit()
        lower.rung("LD [%MW20>0]", "ST " + gate)
        lower.timer(0, Timer("TON", 20, 10), gate, capture=False)
        lower.rung("LD %TM0.Q", "ST %Q0.0")
        program = self.finalize(lower)
        self.assertEqual(program.rungs[0], ["BLK %TM0", "LD [%MW20>0]", "IN", "END_BLK"])
        self.assertEqual(program.metadata["boolean_copy_transfer_validation"]["proved"], 1)
        fixture = Path(__file__).parent / "fixtures" / "official_tm200ce40t_timer_10ms.smbp"
        exported = write_project(program, fixture, self.work / "comparison-timer.smbp")
        self.assertEqual(program.rungs, exported.rungs)
        for candidate in (program, exported):
            machine = Machine(candidate)
            machine.indeterminate.words[20] = (1, "feedback word unavailable")
            with self.assertRaisesRegex(CompileError, "feedback word unavailable"):
                machine.step()
            self.assertIsNone(machine.timers[0].start)
            machine.write_number("%MW20", 7)
            self.assertEqual([machine.step()[0] for _ in range(3)], [False, False, True])

    def test_scan_stable_input_image_replaces_nonadjacent_private_reads(self):
        lower = Lowerer()
        snapshot = lower.copy("%I0.0", "scan_input")
        lower.rung("LD " + snapshot, "ST %Q0.0")
        lower.rung("LD %I0.1", "ST %Q0.1")
        lower.rung("LD %I0.1", "ANDN " + snapshot, "ST %Q0.2")
        program = self.finalize(lower)
        self.assertEqual(program.rungs, [
            ["LD %I0.0", "ST %Q0.0"],
            ["LD %I0.1", "ST %Q0.1"],
            ["LD %I0.1", "ANDN %I0.0", "ST %Q0.2"],
        ])
        self.assertEqual(program.metadata["boolean_copy_transfer_validation"]["proved"], 1)
        template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_timer_10ms.smbp"
        exported = write_project(program, template, self.work / "input-image.smbp")
        frames = [{"inputs": {0: a, 1: b}} for a, b in ((0, 0), (0, 1), (1, 0), (1, 1))]
        self.assertEqual([row[:3] for row in self.rows(exported, frames)],
                         [[0, 0, 0], [0, 1, 1], [1, 0, 0], [1, 1, 0]])

    def test_sampled_input_edge_forwards_to_one_series_load_with_source_locations(self):
        template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"
        frames = [{"inputs": {0: level, 1: True}} for level in (0, 1, 1, 0, 0)]
        expected = {"LDR": [False, True, False, False, False],
                    "LDF": [False, False, False, True, False]}
        capture_origin = {"file": "edge.cpp", "line": 3, "column": 5}
        write_origin = {"file": "edge.cpp", "line": 4, "column": 5}
        consumer_origin = {"file": "edge.cpp", "line": 5, "column": 5}
        for opcode, outputs in expected.items():
            with self.subTest(opcode=opcode):
                lower = Lowerer(reserved_words={20})
                edge = lower.bit("captured_edge")
                lower.rung(opcode + " %I0.0", "ST " + edge)
                lower.rung("LD 1", "[%MW20:=11]")
                lower.rung("LD " + edge, "AND %I0.1", "ST %Q0.0")
                lower.program.metadata["rung_origins"] = [capture_origin, write_origin, consumer_origin]
                program = self.finalize(lower)
                rungs = [["LD 1", "[%MW20:=11]"], [opcode + " %I0.0", "AND %I0.1", "ST %Q0.0"]]
                self.assertEqual(program.rungs, rungs)
                self.assertEqual(program.metadata["boolean_copy_transfer_validation"]["proved"], 1)
                origin = program.metadata["rung_origins"][1]
                self.assertEqual(origin["line"], 5)
                self.assertEqual(origin["instruction_origins"], [capture_origin, consumer_origin, consumer_origin])
                exported = write_project(program, template, self.work / (opcode + ".smbp"))
                self.assertEqual(exported.rungs, rungs)
                self.assertEqual([row[0] for row in self.rows(exported, frames)], outputs)

    def test_sampled_input_edge_preserves_fault_order_and_falls_back_without_proof(self):
        for force_inconclusive in (False, True):
            with self.subTest(force_inconclusive=force_inconclusive):
                lower = Lowerer(reserved_words={20, 21})
                edge = lower.bit("captured_edge")
                lower.rung("LDR %I0.0", "ST " + edge)
                lower.rung("LD 1", "[%MW21:=7]")
                lower.rung("LD [%MW20=0]", "ST %Q0.1")
                lower.rung("LD " + edge, "ST %Q0.0")
                if force_inconclusive:
                    with patch("m200.copy_fusion.prove_series", return_value=Proof("inconclusive", "test limit")):
                        program = self.finalize(lower)
                    self.assertEqual(program.rungs[0], ["LDR %I0.0", "ST %M0"])
                    self.assertEqual(program.metadata["boolean_copy_transfer_validation"]["inconclusive"], 1)
                else:
                    program = self.finalize(lower)
                    self.assertEqual(program.rungs[-1], ["LDR %I0.0", "ST %Q0.0"])
                machine = Machine(program)
                machine.indeterminate.words[20] = (1, "state unavailable")
                with self.assertRaisesRegex(CompileError, "state unavailable"):
                    machine.step({0: True})
                self.assertEqual(machine.words[21], 7)
                self.assertFalse(machine.outputs[0])
                machine.write_number("%MW20", 0)
                self.assertEqual(machine.step({0: True})[:2], [False, True])
                machine.step({0: False})
                self.assertEqual(machine.step({0: True})[:2], [True, True])

    def test_sampled_input_edge_keeps_a_capture_bypassed_by_a_jump(self):
        lower = Lowerer()
        resume = lower.new_label()
        edge = lower.bit("conditionally_captured_edge")
        lower.jump(resume, "%I0.1")
        lower.rung("LDR %I0.0", "ST " + edge)
        lower.label(resume)
        lower.rung("LD " + edge, "ST %Q0.0")
        program = self.finalize(lower)
        frames = [{"inputs": inputs} for inputs in ({0: True}, {1: True})]
        self.assertEqual([row[0] for row in self.rows(program, frames)], [True, True])

    def test_private_capture_checks_for_a_later_write_to_the_original_cell(self):
        for mutates in (False, True):
            with self.subTest(mutates=mutates):
                lower = Lowerer()
                produced = lower.timer(0, Timer("TON", 0, 10), "%I0.2")
                # Keep the non-adjacent capture separate from TON coil fusion.
                lower.rung("LD %I0.1", "ST %Q0.2")
                snapshot = lower.copy(produced, "saved_timer_result")
                if mutates:
                    lower.rung("LD 0", "ST " + produced)
                lower.rung("LD %I0.0", "AND " + snapshot, "ST %Q0.0")
                lower.rung("LD " + snapshot, "ST %Q0.1")
                if mutates:
                    lower.rung("LD " + produced, "ST %Q0.3")
                    lower.rung("LD " + produced, "ST %Q0.4")
                program = self.finalize(lower)
                proof = program.metadata.get("boolean_copy_transfer_validation", {})
                self.assertEqual(proof.get("proved", 0), int(not mutates))
                frames = [{"inputs": {0: True, 2: True}}, {"inputs": {0: True}}]
                self.assertEqual([row[:2] for row in self.rows(program, frames)], [[True, True], [False, False]])
                if mutates:
                    self.assertEqual([row[3:5] for row in self.rows(program, frames)], [[False, False]] * 2)

    def test_jump_that_bypasses_input_snapshot_keeps_the_old_value(self):
        lower = Lowerer()
        resume = lower.new_label()
        lower.jump(resume, "%I0.0")
        snapshot = lower.copy("%I0.1", "conditionally_refreshed_input")
        lower.label(resume)
        lower.rung("LD " + snapshot, "ST %Q0.0")
        lower.rung("LD " + snapshot, "ST %Q0.1")
        program = self.finalize(lower)
        frames = [{"inputs": {1: True}}, {"inputs": {0: True}}]
        self.assertEqual([row[:2] for row in self.rows(program, frames)], [[True, True], [True, True]])

    def test_latched_state_capture_can_be_forwarded_only_until_the_next_write(self):
        for writes_between in (False, True):
            with self.subTest(writes_between=writes_between):
                lower = Lowerer(reserved_words={30})
                armed = lower.bit("armed", persistent=True)
                lower.rung("LD %I0.0", "ST " + armed)
                lower.rung("LD %I0.1", "S " + armed)
                snapshot = lower.copy(armed, "arm_snapshot")
                lower.rung("LD %I0.2", "ST %Q0.1")
                lower.rung("LD " + snapshot, "[%MW30:=1]")
                if writes_between:
                    lower.rung("LD %I0.3", "R " + armed)
                lower.rung("LDN " + snapshot, "[%MW30:=0]")
                lower.rung("LD %I0.4", "R " + armed)
                lower.rung("LD " + armed, "ST %Q0.0")
                program = self.finalize(lower)
                proof = program.metadata.get("boolean_copy_transfer_validation", {})
                self.assertEqual(proof.get("proved", 0), int(not writes_between))
                machine = Machine(program)
                for inputs, expected in (({1: True, 3: True}, 1), ({3: True}, 0), ({0: True, 4: True}, 1)):
                    machine.step(inputs)
                    self.assertEqual(machine.words[30], expected)

    def test_official_negated_coil_graph_round_trips(self):
        fixture = Path(__file__).parent / "fixtures" / "official_tm200ce40t_negated_coil.smbp"
        provenance = json.loads(fixture.with_suffix(".provenance.json").read_text())
        self.assertEqual(hashlib.sha256(fixture.read_bytes()).hexdigest(), provenance["sha256"])
        program = load_project(fixture)
        self.assertEqual(program.rungs, [provenance["rung"]])
        output = self.work / "negative-coil.smbp"
        exported = write_project(program, fixture, output)
        self.assertEqual(exported.rungs, program.rungs)
        self.assertIn(b"<ElementType>NegativeCoil</ElementType>", output.read_bytes())
        self.assertEqual(
            [row[0] for row in self.rows(exported, [{"inputs": {0: a, 1: b}} for a in (0, 1) for b in (0, 1)])],
            provenance["verified_output_truth_table"],
        )
        output.write_bytes(output.read_bytes().replace(b">NegativeCoil<", b">Coil<", 1))
        with self.assertRaisesRegex(CompileError, "IL and Ladder graphics do not agree"):
            load_project(output)

    def test_register_comparison_uses_a_proof_even_when_a_scratch_word_fits(self):
        source = "plc::Fifo queue{0};void scan(){plc::output(0,queue.output()==0);}"
        proved = self.compile(source)
        self.assertIn(["LD [%R0.O=0]", "ST %Q0.0"], proved.rungs)
        self.assertEqual(proved.metadata["register_comparison_translation_validation"]["proved"], 1)
        with patch("m200.copy_fusion.prove_register_comparison", return_value=Proof("inconclusive", "test limit")):
            pending = self.compile(source)
        self.assertTrue(any(line.endswith(":=%R0.O]") for rung in pending.rungs for line in rung))
        self.assertTrue(Machine(pending).step({})[0])

    def test_interlock_shortens_exclusive_sampled_requests_after_proof(self):
        source = Path(__file__).resolve().parents[1] / "examples/compiler_reliability/interlock/interlock.cpp"
        template = Path(__file__).parent / "fixtures" / "official_tm200ce40t_timer_10ms.smbp"
        program = compile_source(source)
        selector = [["LD %M0", "[%MW0:=1]"], ["LD %M0", "AND %I0.1", "[%MW0:=2]"]]
        self.assertIn(selector[0], program.rungs)
        index = program.rungs.index(selector[0])
        self.assertEqual(program.rungs[index:index + 2], selector)
        self.assertEqual([loc["line"] for loc in program.metadata["rung_origins"][index:index + 2]], [35, 36])
        self.assertEqual(program.metadata["sampled_request_literal_translation_validation"],
                         {"proved": 1, "instructions_removed": 1})
        exported = write_project(program, template, self.work / "packed-request.smbp")
        native_index = exported.rungs.index(selector[0])
        self.assertEqual(exported.rungs[native_index:native_index + 2], selector)
        self.assertEqual(exported.metadata["native_edge_scan_translation_validation"]["proved"], 1)
        for inputs, expected in (({0: True, 2: True}, 1), ({1: True, 2: True}, 2),
                                 ({0: True, 1: True, 2: True}, 0)):
            with self.subTest(inputs=inputs):
                vm = Machine(exported)
                vm.step({2: True})
                vm.step(inputs)
                self.assertEqual(vm.words[50], expected)

        def refuse_request_selector(before, after, **scope):
            if scope.get("instruction_limit") == 64:
                return Proof("inconclusive", "test request proof limit")
            return prove_series(before, after, **scope)

        with patch("m200.copy_fusion.prove_series", side_effect=refuse_request_selector):
            fallback = compile_source(source)
        self.assertNotIn(selector[0], fallback.rungs)
        self.assertIn(["LD %M2", "AND %M0", "[%MW0:=1]"], fallback.rungs)
        self.assertIn(["LD %M2", "AND %M1", "[%MW0:=2]"], fallback.rungs)
        self.assertEqual(fallback.metadata["sampled_request_literal_translation_validation"]["inconclusive"], 1)

    def test_held_second_request_keeps_first_edge_selection_and_a_replay(self):
        lower = Lowerer(reserved_words={20, 21})
        left, right, gate, event = (lower.bit() for _ in range(4))
        phase = lower.word("i16").code
        lower.rung("LDR %I0.0", "ST " + left)
        lower.rung("LDR %I0.1", "ST " + right)
        lower.rung("LD [%MW20=0]", "AND %I0.2", "ST " + gate)
        lower.rung("LD 1", f"[{phase}:=7]")
        lower.rung("LD " + gate, "AND " + left, f"[{phase}:=1]")
        lower.rung("LD " + gate, "AND " + right, f"[{phase}:=2]")
        lower.rung("LD " + left, "OR " + right, "AND " + gate, "ST " + event)
        lower.rung("LD 1", f"[%MW21:={phase}]")
        lower.rung("LD " + event, "ST %Q0.0")
        program = self.finalize(lower)
        checks = program.metadata["sampled_request_literal_translation_validation"]
        self.assertEqual(checks["disproved"], 1)
        replay = replay_proof(checks["counterexamples"][0])
        self.assertEqual(replay["status"], "counterexample_reproduced")
        self.assertEqual(replay["reason"], "final word image changes")
        self.assertEqual(replay["observations"]["original"]["raw_words"][phase], 1)
        self.assertEqual(replay["observations"]["candidate"]["raw_words"][phase], 2)

        inputs = {0: True, 1: True, 2: True}
        machine = Machine(program)
        self.assertFalse(machine.step({1: True})[0])
        self.assertTrue(machine.step(inputs)[0])
        self.assertEqual(machine.words[21], 1)

        machine = Machine(program)
        machine.words[21] = 17
        machine.indeterminate.words[20] = (1, "state word unavailable")
        with self.assertRaisesRegex(CompileError, "state word unavailable"):
            machine.step(inputs)
        self.assertEqual(machine.words[21], 17)
        self.assertFalse(machine.outputs[0])

    def test_fusion_report_accounts_for_every_removed_rung(self):
        examples = Path(__file__).resolve().parents[1] / "examples" / "compiler_reliability"
        cases = [compile_source(examples / name / f"{name}.cpp") for name in ("interlock", "feedback")]
        cases.append(self.compile("plc::Fifo q{0};void scan(){plc::output(0,q.output()==0);}"))
        for program in cases:
            metadata = program.metadata
            proof_families = (
                "boolean_copy_transfer_validation", "register_comparison_translation_validation",
                "copy_fusion_translation_validation", "numeric_copy_translation_validation",
                "contextual_numeric_copy_translation_validation",
                "owned_counter_translation_validation",
                "serial_word_increment_translation_validation",
                "word_selector_translation_validation",
                "arming_guard_translation_validation", "arming_load_translation_validation",
                "word_capture_translation_validation",
            )
            proved = sum(metadata.get(family, {}).get("proved", 0) for family in proof_families)
            self.assertGreater(proved, 0)
            branch_rungs = metadata.get("branch_fusion_translation_validation", {}).get("rungs_removed", 0)
            timer_rungs = metadata.get("timer_output_translation_validation", {}).get("rungs_removed", 0)
            self.assertEqual(metadata["copy_fusion"]["eliminated_rungs"], proved + branch_rungs + timer_rungs)

    def test_single_use_load_keeps_index_error_before_following_flag_read(self):
        lower = Lowerer({0}, {0})
        lower.rung("LD 1", "ST %M0")
        lower.rung("LD 1", "[%MW0:=-32768]")
        loaded = lower.copy("%M0[%MW0]")
        out = lower.binary("&&", loaded, "%S20")
        lower.assign("%Q0.0", out)
        program = self.finalize(lower)
        self.assertTrue(self.rows(program, [{}])[0][0])
        self.assertGreater(program.metadata["boolean_copy_transfer_validation"]["proved"], 0)

    def test_private_snapshot_forwards_into_short_circuit_contact(self):
        for operator, expected in (
            ("AND", [[0, 0, 0], [0, 1, 1], [0, 0, 0], [1, 1, 1]]),
            ("ANDN", [[0, 0, 0], [0, 1, 1], [1, 0, 0], [0, 1, 1]]),
        ):
            with self.subTest(operator=operator):
                lower = Lowerer()
                value = lower.binary("&&", "%I0.0", "%I0.2")
                lower.assign("%Q0.1", "%I0.2")
                condition_origin = {"file": "condition.cpp", "line": 7, "column": 5}
                lower.origin = condition_origin
                snapshot = lower.copy(value, "guard_rhs")
                lower.rung("LD %I0.1", operator + " " + snapshot, "ST %Q0.0")
                lower.assign("%Q0.2", value)  # the source stays live past the copy
                lower.program.metadata["rung_origins"] = lower.origins
                program = self.finalize(lower)
                self.assertEqual(len(program.rungs), 4)
                condition = next(i for i, rung in enumerate(program.rungs) if rung[-1] == "ST %Q0.0")
                self.assertEqual(program.metadata["rung_origins"][condition], condition_origin)
                path = self.work / (operator + ".smbp")
                exported = write_project(program, Path(__file__).parent / "fixtures/synthetic.smbp", path)
                frames = [{"inputs": {0: a, 1: b, 2: a}} for b in (0, 1) for a in (0, 1)]
                for candidate in (program, exported):
                    self.assertEqual([row[:3] for row in self.rows(candidate, frames)], expected)

    def test_public_bit_snapshot_can_fault_even_when_later_contact_is_skipped(self):
        lower = Lowerer(reserved=range(8), reserved_words={0})
        lower.rung("LD 1", "[%MW0:=1 / 0]")
        lower.rung("LD 1", "[%M0:8:=%MW0]")
        value = lower.copy("%M0", "faulting_read")
        lower.rung("LD %I0.1", "AND " + value, "ST %Q0.0")
        with self.assertRaisesRegex(CompileError, "indeterminate integer result observed"):
            Machine(self.finalize(lower)).step({1: False})

    def test_negated_output_snapshot_cannot_hide_an_eager_read_fault(self):
        lower = Lowerer(reserved_words={0})
        lower.rung("LD 1", "[%MW0:=1 / 0]")
        lower.rung("LD 1", "[%Q0.0:8:=%MW0]")
        value = lower.neg("%Q0.0")
        lower.rung("LD %I0.1", "AND " + value, "ST %Q0.8")
        program = self.finalize(lower)
        with self.assertRaisesRegex(CompileError, "indeterminate integer result observed"):
            Machine(program).step({1: False})
        replay = program.metadata["copy_fusion_translation_validation"]["counterexamples"][0]["witness"]
        self.assertIn("%Q0.0", replay["state"]["indeterminate"])
        self.assertEqual(replay["original"]["fault"], "%Q0.0")
        self.assertIsNone(replay["candidate"]["fault"])

    def test_compiler_owned_persistent_bit_may_be_read_in_a_proved_contact(self):
        lower = Lowerer()
        state = lower.bit("persistent_state", persistent=True)
        lower.rung("LD %I0.0", "ST " + state)
        lower.assign("%Q0.1", "%I0.2")
        negated = lower.neg(state)
        lower.rung("LD %I0.1", "AND " + negated, "ST %Q0.0")
        program = self.finalize(lower)
        self.assertEqual(len(program.rungs), 3)
        validation = program.metadata["copy_fusion_translation_validation"]
        self.assertEqual(validation["proved"], 1)
        self.assertEqual(validation["disproved"], 0)
        self.assertTrue(Machine(program).step({1: True})[0])
        self.assertFalse(Machine(program).step({0: True, 1: True})[0])

    def test_dead_guard_chains_become_one_series_rung_with_comparison(self):
        lower = Lowerer(reserved_words={0})
        origin = {"file": "contacts.cpp", "line": 6, "column": 5}
        lower.origin = origin
        guard = lower.binary("&&", "%I0.0", "%I0.1")
        qualified = lower.bit("comparison_guard")
        lower.rung("LD " + guard, "AND [%MW0>0]", "ST " + qualified)
        lower.rung("LD " + qualified, "ANDN %I0.2", "ST %Q0.0")
        lower.program.metadata["rung_origins"] = lower.origins
        program = self.finalize(lower)
        self.assertEqual(program.metadata["rung_origins"], [origin])
        self.assertEqual(program.metadata["copy_fusion_translation_validation"]["proved"], 2)
        output = self.work / "series.smbp"
        exported = write_project(program, Path(__file__).parent / "fixtures/synthetic.smbp", output)
        for candidate in (program, exported):
            self.assertEqual(candidate.rungs, [[
                "LD %I0.0", "AND %I0.1", "AND [%MW0>0]", "ANDN %I0.2", "ST %Q0.0",
            ]])
            for first, second, inhibit, word, result in (
                (False, True, False, 1, False),
                (True, False, False, 1, False),
                (True, True, False, -1, False),
                (True, True, False, 1, True),
                (True, True, True, 1, False),
            ):
                machine = Machine(candidate)
                machine.words[0] = word
                self.assertEqual(machine.step({0: first, 1: second, 2: inhibit})[0], result)

    def test_series_fusion_preserves_comparison_fault_only_when_guard_is_true(self):
        lower = Lowerer(reserved_words={0})
        lower.rung("LD 1", "[%MW0:=1 / 0]")
        guard = lower.binary("&&", "%I0.0", "%I0.1")
        lower.rung("LD " + guard, "AND [%MW0>0]", "ST %Q0.0")
        program = self.finalize(lower)
        self.assertEqual(len(program.rungs), 2)
        self.assertFalse(Machine(program).step({0: True, 1: False})[0])
        with self.assertRaisesRegex(CompileError, "indeterminate integer result observed"):
            Machine(program).step({0: True, 1: True})

    def test_series_guard_reused_later_stays_available_across_a_write(self):
        lower = Lowerer(reserved_words={0})
        guard = lower.binary("&&", "%I0.0", "%I0.1")
        lower.rung("LD " + guard, "AND [%MW0>0]", "ST %Q0.0")
        lower.rung("LD 1", "[%MW0:=0]")
        lower.assign("%Q0.1", guard)
        program = self.finalize(lower)
        machine = Machine(program)
        self.assertEqual(machine.step({0: True, 1: True})[:2], [False, True])

    def test_series_comparison_keeps_its_rung_when_native_width_would_overflow(self):
        lower = Lowerer(reserved_words={0})
        guard = lower.bit("width_guard")
        lower.rung("LD %I0.0", *[f"AND %I0.{i}" for i in range(1, 9)], "ST " + guard)
        lower.rung("LD " + guard, "AND [%MW0=0]", "ST %Q0.0")
        program = self.finalize(lower)
        path = self.work / "wide.smbp"
        exported = write_project(program, Path(__file__).parent / "fixtures/synthetic.smbp", path)
        self.assertEqual(len(exported.rungs), 2)
        self.assertTrue(Machine(exported).step({i: True for i in range(9)})[0])

    def test_different_source_origins_keep_separate_series_rungs(self):
        lower = Lowerer()
        lower.origin = {"file": "origins.cpp", "line": 2, "column": 5}
        guard = lower.binary("&&", "%I0.0", "%I0.1")
        lower.origin = {"file": "origins.cpp", "line": 3, "column": 5}
        lower.rung("LD " + guard, "AND %I0.2", "ST %Q0.0")
        lower.program.metadata["rung_origins"] = lower.origins
        program = self.finalize(lower)
        self.assertEqual([origin["line"] for origin in program.metadata["rung_origins"]], [2, 3])
        self.assertTrue(Machine(program).step({i: True for i in range(3)})[0])

    def test_series_rewrite_with_unsupported_type_retains_original_rungs(self):
        lower = Lowerer(reserved_words={0, 1})
        guard = lower.binary("&&", "%I0.0", "%I0.1")
        lower.rung("LD " + guard, "AND [%MF0>0.0]", "ST %Q0.0")
        program = self.finalize(lower)
        self.assertEqual(len(program.rungs), 2)
        self.assertEqual(program.metadata["copy_fusion_translation_validation"]["inconclusive"], 1)
        machine = Machine(program)
        machine.words[1] = 0x3F80
        self.assertTrue(machine.step({0: True, 1: True})[0])

    def test_dword_comparison_keeps_short_circuit_in_one_exported_rung(self):
        lower = Lowerer(reserved_words={0, 1})
        guard = lower.binary("&&", "%I0.0", "%I0.1")
        lower.rung("LD " + guard, "AND [%MD0<0]", "ST %Q0.0")
        program = self.finalize(lower)
        expected = [["LD %I0.0", "AND %I0.1", "AND [%MD0<0]", "ST %Q0.0"]]
        self.assertEqual(program.rungs, expected)
        self.assertEqual(program.metadata["copy_fusion_translation_validation"]["proved"], 1)
        path = self.work / "dword-guard.smbp"
        exported = write_project(program, Path(__file__).parent / "fixtures/synthetic.smbp", path)
        self.assertEqual(exported.rungs, expected)
        machine = Machine(exported)
        machine.words[1] = 0x8000
        self.assertTrue(machine.step({0: True, 1: True})[0])

    def test_series_rewrite_counterexample_retains_original_and_records_replay(self):
        lower = Lowerer()
        guard = lower.binary("&&", "%I0.0", "%I0.1")
        lower.rung("LD " + guard, "AND %I0.2", "ST %Q0.0")

        def validate_with_bad_contact(before, after, **scope):
            bad = [[line.replace("AND %I0.2", "ANDN %I0.2") for line in after[0]]]
            return prove_series(before, bad, **scope)

        with patch("m200.copy_fusion.prove_series", side_effect=validate_with_bad_contact):
            program = self.finalize(lower)
        self.assertEqual(len(program.rungs), 2)
        validation = program.metadata["copy_fusion_translation_validation"]
        self.assertEqual(validation["disproved"], 1)
        replay = validation["counterexamples"][0]["witness"]
        inputs = {int(key[4:]): value for key, value in replay["state"]["bits"].items()
                  if key.startswith("%I0.")}
        self.assertEqual(Machine(program).step(inputs)[0], replay["original"]["writes"][0][1])
        self.assertNotEqual(replay["original"]["writes"], replay["candidate"]["writes"])

    def test_values_live_around_loop_back_edges_are_not_forwarded_away(self):
        p = self.compile("""void scan(){bool b=plc::input(0);bool old=false;plc::i16 i=0;
while(i<3){old=b;b=!b;if(old){plc::output(0,!plc::output_state(0));}i=plc::add_i16(i,1);}
plc::output(1,b);plc::output(2,old);}""")
        frames = [{}, {"inputs": {0: True}}, {}]
        got = self.rows(p, frames)
        self.assertEqual([r[:3] for r in got], [[1, 1, 0], [1, 0, 1], [0, 1, 0]])
        self.assertEqual(run_native(self.source, frames), got)

    def test_jump_entry_does_not_move_a_copy_across_its_label(self):
        p = self.compile("""void scan(){bool b=false;bool saved=false;
if(plc::input(0)){goto Use;}b=plc::input(1);Use:saved=b;plc::output(0,saved);}""")
        frames = [{"inputs": {0: 1, 1: 1}}, {"inputs": {1: 1}}, {}]
        got = self.rows(p, frames)
        self.assertEqual([r[:1] for r in got], [[0], [1], [0]])
        self.assertEqual(run_native(self.source, frames), got)

    def test_comparison_forwarding_does_not_exceed_ladder_column_limit(self):
        lower = Lowerer()
        comparison = lower.copy("[%MW0=0]")
        out = lower.bit()
        lower.rung("LD " + comparison, *[f"AND %I0.{i}" for i in range(9)], "ST " + out)
        lower.assign("%Q0.0", out)
        p = self.finalize(lower)
        dest = self.work / "bounded.smbp"
        write_project(p, Path(__file__).parent / "fixtures/synthetic.smbp", dest)
        self.assertTrue(
            self.rows(load_project(dest), [{"inputs": {i: True for i in range(9)}}])[0][
                0
            ]
        )

    def finalize(self, lower):
        lower.program.rungs = lower.constant_rungs + lower.program.rungs
        p = lower.storage.finalize(lower.program, lower.constants)
        validate(p)
        return p

    def test_word_bit_alias_counts_as_a_future_use_of_dword(self):
        lower = Lowerer()
        value = lower.numeric("add_i32", [literal(65536, "i32"), literal(1, "i32")])
        view = lower.storage.word_bit(value, 16)
        target = lower.word("i32")
        lower.assign(target, value)
        lower.rung("LD " + view, "ST %Q0.0")
        self.assertTrue(self.rows(self.finalize(lower), [{}])[0][0])

    def test_not_snapshot_stays_before_indexed_contact_that_sets_s20(self):
        lower = Lowerer({0}, {0})
        lower.rung("LD 1", "ST %M0")
        lower.rung("LD 1", "[%MW0:=-32768]")
        old_error = lower.neg("%S20")
        out = lower.binary("&&", "%M0[%MW0]", old_error)
        lower.assign("%Q0.0", out)
        lower.rung("LD %S20", "ST %Q0.1")
        p = self.finalize(lower)
        got = self.rows(p, [{}])
        self.assertEqual(got[0][:2], [True, True])
        source = self.work / "reverse.cpp"
        source.write_text(to_cpp(p))
        self.assertEqual(run_native(source, [{}]), got)


if __name__ == "__main__":
    unittest.main()
