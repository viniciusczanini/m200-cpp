"""Removing emission overhead must preserve flags, labels and memory images."""

from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from m200.frontend import compile_source
from m200.allocation import Storage
from m200.boolean_banks import BooleanConfig
from m200.emission_cleanup import join_literal_word_pairs
from m200.il import Machine, validate
from m200.lower import Lowerer
from m200.model import CompileError, Program
from m200.native import run_native
from m200.numeric import Number, literal
from m200.project import load_project, write_project
from m200.reverse import to_cpp
from m200.scalar_numeric import Indeterminate
from m200.series_proof import Proof


SELF_COPY = re.compile(r"\[(%MW[0-9]+):=\1\]")


class EmissionCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)

    def finish(self, lower, *, optimize=True):
        lower.program.rungs = lower.constant_rungs + lower.program.rungs
        lower.program.metadata.setdefault(
            "rung_origins",
            [{"generated": f"source_{i}"} for i in range(len(lower.program.rungs))],
        )
        program = lower.storage.finalize(lower.program, lower.constants, optimize=optimize)
        validate(program)
        self.assertEqual(len(program.metadata["rung_origins"]), len(program.rungs))
        return program

    def private_copy(self, lower):
        first = lower.word("i16", "first")
        lower.numeric_assign(first, literal(7, "i16"))
        lower.assign("%Q0.0", "%I0.0")
        second = lower.copy(first, "second")
        lower.assign("%Q0.1", "%I0.1")
        lower.numeric_assign(Number("i16", "%MW0"), second)

    def self_copies(self, program):
        return [
            line for rung in program.rungs for line in rung if SELF_COPY.fullmatch(line)
        ]

    def test_private_coalesced_word_copy_is_absent_and_values_survive_dirty_storage(
        self,
    ):
        lower = Lowerer(reserved_words={0})
        self.private_copy(lower)
        # Keep this fixture on the post-allocation cleanup path.
        lower.program.rungs[1].insert(0, lower.new_label() + ":")
        program = self.finish(lower)
        self.assertEqual(self.self_copies(program), [])
        self.assertEqual(program.metadata["emission_cleanup_translation_validation"]["proved"], 1)
        frames = [{"inputs": {0: a, 1: b}} for a, b in [(0, 0), (1, 0), (0, 1), (1, 1)]]
        destination = self.work / "copy.smbp"
        write_project(
            program, Path(__file__).parent / "fixtures/synthetic.smbp", destination
        )
        recovered = self.work / "copy.cpp"
        recovered.write_text(to_cpp(load_project(destination)))
        for candidate in (
            program,
            load_project(destination),
            compile_source(recovered),
        ):
            machine = Machine(candidate)
            machine.memory = [True] * 1024
            machine.words = [0x2468] * 8000
            for frame, expected in zip(frames, [[0, 0], [1, 0], [0, 1], [1, 1]]):
                self.assertEqual(machine.step(frame["inputs"])[:2], expected)
                self.assertEqual(machine.words[0], 7)
        self.assertEqual(
            [q[:2] for q in run_native(recovered, frames)],
            [[0, 0], [1, 0], [0, 1], [1, 1]],
        )

    def test_poisoned_arithmetic_does_not_inherit_another_word_backing_bits(self):
        source = self.work / "arithmetic.cpp"
        source.write_text("""#include <plc.hpp>
void scan(){
    plc::i16 a=plc::add_i16(plc::read_word(8),1);
    plc::write_word(10,a);
    plc::i16 b=plc::div_i16(1,0);
    plc::write_word(11,b);
    plc::output(0,plc::read_word(11)==0);
}
""")
        for optimize in (False, True):
            with self.subTest(optimize=optimize):
                program = compile_source(source, optimize=optimize)
                fixture = Path(__file__).parent / "fixtures/official_tm200ce40t_memory.smbp"
                exported = write_project(program, fixture, self.work / "arithmetic.smbp")
                for candidate in (program, exported):
                    machine = Machine(candidate)
                    machine.words[8] = 1234
                    with self.assertRaisesRegex(CompileError, "integer division by zero"):
                        machine.step()
                    self.assertEqual(machine.words[10:12], [1235, 0])
                    self.assertEqual(machine.indeterminate.words[11], (65535, "integer division by zero"))

    def test_aborted_first_scan_cannot_prove_steady_state_words_are_defined(self):
        lower = Lowerer(reserved_words={0, 1})
        retained = lower.word("i16", "retained", persistent=True).code
        result = lower.word("i16", "result").code
        scratch = lower.word("i16", "scratch").code
        lower.program.rungs = [
            ["LD %S13", f"[{retained}:=7]"],
            ["LDN %S13", "JMPC %L0"],
            ["LD 1", f"[{retained}:=7 / 0]"],
            ["LD 1", f"AND [{retained}=0]", "ST %Q0.0"],
            ["LD 1", f"[{retained}:=7]"],
            ["%L0:", "LD 1", f"[{result}:=11]"],
            ["LD 1", f"[{scratch}:=99]"],
            ["LD 1", f"[%MW1:={scratch}]"],
            ["LD 1", f"[{result}:={retained} + 1]"],
            ["LD 1", f"[%MW0:={result}]"],
        ]
        program = self.finish(lower, optimize=False)
        destination = self.work / "aborted.smbp"
        fixture = Path(__file__).parent / "fixtures/official_tm200ce40t_memory.smbp"
        for candidate in (program, write_project(program, fixture, destination)):
            machine = Machine(candidate)
            with self.assertRaisesRegex(CompileError, "integer division by zero"):
                machine.step()
            machine.step()
            self.assertEqual(machine.words[:2], [11, 99])
            self.assertEqual(machine.indeterminate.words[0], (65535, "integer division by zero"))

    def test_aborted_scan_cannot_leak_scratch_storage_into_the_next_scan(self):
        lower = Lowerer(reserved_words={0, 1, 8})
        result = lower.word("i16", "result").code
        scratch = lower.word("i16", "scratch").code
        lower.program.rungs = [
            ["LD %S13", f"[{result}:=11]"],
            ["LDN %S13", "JMPC %L0"],
            ["LD 1", f"[{scratch}:=99]"],
            ["LD 1", f"[%MW1:={scratch}]"],
            ["LD 1", "AND [%MW8=0]", "ST %Q0.0"],
            ["LD 1", f"[{result}:=11]"],
            ["%L0:", "LD 1", f"[{result}:=7 / 0]"],
            ["LD 1", f"[%MW0:={result}]"],
        ]
        program = self.finish(lower, optimize=False)
        machine = Machine(program)
        machine.indeterminate.write(8, 1, Indeterminate("unavailable word"))
        with self.assertRaisesRegex(CompileError, "unavailable word"):
            machine.step()
        machine.step()
        self.assertEqual(machine.words[:2], [11, 99])
        self.assertEqual(machine.indeterminate.words[0], (65535, "integer division by zero"))

    def test_a_conditional_definition_does_not_prove_arithmetic_overwrites_backing_bits(self):
        source = self.work / "conditional-definition.cpp"
        source.write_text("""#include <plc.hpp>
void scan(){
    plc::i16 a=plc::add_i16(plc::read_word(8),1);
    plc::write_word(10,a);
    if(plc::input(0)){plc::write_word(9,7);}
    plc::i16 b=plc::add_i16(plc::read_word(9),1);
    plc::write_word(11,b);
    plc::output(0,plc::read_word(11)==8);
}
""")
        program = compile_source(source)
        machine = Machine(program)
        machine.words[8] = 1234
        machine.indeterminate.write(9, 1, Indeterminate("retained word"))
        with self.assertRaisesRegex(CompileError, "retained word"):
            machine.step()
        self.assertEqual(machine.words[10:12], [1235, 0])
        self.assertTrue(machine.step({"0": True})[0])
        self.assertEqual(machine.words[11], 8)

    def test_private_coalesced_bit_copy_is_absent_in_il_and_project(self):
        lower = Lowerer()
        first = lower.copy("%I0.0", "first")
        lower.assign("%Q0.0", "%I0.1")
        # A label leaves the copy for the post-allocation pass rather than
        # the separate straight-line capture proof.
        lower.program.rungs[-1].insert(0, lower.new_label() + ":")
        second = lower.copy(first, "second")
        lower.assign("%Q0.1", "%I0.2")
        lower.assign("%Q0.2", second)
        program = self.finish(lower)
        self.assertEqual(program.metadata["emission_cleanup_translation_validation"]["proved"], 1)
        destination = self.work / "bit-copy.smbp"
        exported = write_project(
            program, Path(__file__).parent / "fixtures/synthetic.smbp", destination
        )
        for candidate in (program, exported):
            self.assertEqual(len(candidate.rungs), 4)
            machine = Machine(candidate)
            machine.memory = [True] * 1024
            for inputs, expected in (
                ({1: True}, [True, False, False]),
                ({0: True, 2: True}, [False, True, True]),
                ({}, [False, False, False]),
            ):
                self.assertEqual(machine.step(inputs)[:3], expected)

    def test_labelled_bit_copy_remains_a_jump_target(self):
        lower = Lowerer()
        first = lower.copy("%I0.0", "first")
        target = lower.new_label()
        lower.jump(target, "%I0.1")
        lower.assign("%Q0.0", "%I0.2")
        second = lower.copy(first, "second")
        lower.program.rungs[-1].insert(0, target + ":")
        lower.assign("%Q0.1", second)
        program = self.finish(lower)
        labelled = next(rung for rung in program.rungs if rung[0] == target + ":")
        self.assertEqual(labelled[1].removeprefix("LD "), labelled[2].removeprefix("ST "))
        self.assertEqual(Machine(program).step({0: True, 1: True, 2: True})[:2], [False, True])

    def test_public_bit_self_copy_still_reads_indeterminate_packed_write(self):
        lower = Lowerer(reserved=range(8), reserved_words={0})
        lower.rung("LD 1", "[%MW0:=1 / 0]")
        lower.rung("LD 1", "[%M0:8:=%MW0]")
        lower.rung("LD %M0", "ST %M0")
        program = self.finish(lower)
        self.assertIn(["LD %M0", "ST %M0"], program.rungs)
        with self.assertRaisesRegex(CompileError, "indeterminate integer result observed"):
            Machine(program).step()

    def test_public_word_self_store_is_preserved(self):
        lower = Lowerer(reserved_words={0})
        lower.numeric_assign(Number("i16", "%MW0"), Number("i16", "%MW0"))
        program = self.finish(lower)
        self.assertEqual(self.self_copies(program), ["[%MW0:=%MW0]"])

    def test_literal_word_pair_does_not_merge_two_live_input_reads(self):
        rungs = [["LD %I0.0", "[%MW0:=1]"], ["LD %I0.0", "[%MW1:=2]"]]
        program = Program(rungs, boolean=BooleanConfig(input_image_stable=False))
        join_literal_word_pairs(program)
        self.assertEqual(program.rungs, rungs)
        self.assertNotIn("literal_word_pair_translation_validation", program.metadata)
        machine = Machine(program)
        machine.words[0] = 0xF123
        machine.step({})
        self.assertEqual(machine.words[0] & 65535, 0xF123)

    def test_float_self_copy_preserves_ieee_payload_without_arithmetic_effect(self):
        lower = Lowerer()
        value = lower.word("f32", "ieee_copy_if_enabled")
        guard = lower.copy("%I0.0")
        lower.numeric_assign(value, value, guard)
        program = self.finish(lower)
        line = next(line for rung in program.rungs for line in rung if ":=" in line)
        address = int(re.search(r"%MF([0-9]+)", line)[1])
        # Include finite data, infinity, a quiet NaN payload and signaling NaN
        # bits. A copy is not floating arithmetic and must preserve the bytes.
        for payload in ([0, 0x3F80], [0, 0x7F80], [0x1234, 0x7FC0], [1, 0x7F80]):
            with self.subTest(payload=payload):
                machine = Machine(program)
                machine.words[address:address + 2] = payload
                machine.arithmetic.carry = machine.arithmetic.overflow = True
                machine.arithmetic.float_status = 4
                for enabled in (False, True):
                    machine.step({0: enabled})
                    self.assertEqual(machine.words[address:address + 2], list(payload))
                    self.assertTrue(machine.arithmetic.carry and machine.arithmetic.overflow)
                    self.assertEqual(machine.arithmetic.float_status, 4)

    def test_private_copy_cleanup_keeps_carry_and_overflow(self):
        lower = Lowerer(reserved_words={0, 1})
        lower.rung("LD 1", "[%MW1:=-32768]")
        lower.rung("LD 1", "[%MW1:=SHL(%MW1,1)]")
        lower.rung("LD 1", "[%MW1:=32767]")
        lower.rung("LD 1", "[%MW1:=%MW1 + 1]")
        self.private_copy(lower)
        lower.assign("%Q0.2", "%S17")
        lower.assign("%Q0.3", "%S18")
        program = self.finish(lower)
        self.assertEqual(Machine(program).step({})[:4], [0, 0, 1, 1])
        source = self.work / "flags.cpp"
        source.write_text(to_cpp(program))
        self.assertEqual(run_native(source, [{}])[0][:4], [0, 0, 1, 1])

    def test_label_attaches_to_the_real_statement_and_keeps_its_origin(self):
        lower = Lowerer()
        target = lower.new_label()
        lower.jump(target)
        lower.label(target)
        lower.assign("%Q0.0", "%I0.0")
        real_origin = {
            "generated": f"source_{len(lower.constant_rungs) + len(lower.program.rungs) - 1}"
        }
        program = self.finish(lower)
        labelled = [r for r in program.rungs if r[0] == target + ":"]
        self.assertEqual(labelled, [[target + ":", "LD %I0.0", "ST %Q0.0"]])
        index = program.rungs.index(labelled[0])
        self.assertEqual(program.metadata["rung_origins"][index], real_origin)
        destination = self.work / "label.smbp"
        write_project(
            program, Path(__file__).parent / "fixtures/synthetic.smbp", destination
        )
        for candidate in (program, load_project(destination)):
            machine = Machine(candidate)
            self.assertEqual(
                [machine.step({0: bit})[0] for bit in (0, 1, 0)], [0, 1, 0]
            )

    def test_loop_back_edges_and_exit_labels_keep_all_iterations_in_one_scan(self):
        source = self.work / "loop.cpp"
        source.write_text("""#include <plc.hpp>
void scan(){plc::i16 n=0;plc::i16 sum=0;
while(n<5){sum=plc::add_i16(sum,n);n=plc::add_i16(n,1);}
plc::write_word(0,sum);plc::output(0,sum==10);}
""")
        program = compile_source(source)
        machine = Machine(program)
        for _ in range(3):
            self.assertTrue(machine.step({})[0])
            self.assertEqual(machine.words[0], 10)
        self.assertEqual([q[0] for q in run_native(source, [{}, {}, {}])], [1, 1, 1])

    def test_label_anchor_is_retained_when_proof_is_inconclusive(self):
        lower = Lowerer()
        label = lower.new_label()
        lower.jump(label, "%I0.1")
        lower.label(label)
        lower.assign("%Q0.0", "%I0.0")
        with patch("m200.emission_cleanup.prove_series", return_value=Proof("inconclusive", "fixture")):
            program = self.finish(lower)
        labelled = next(rung for rung in program.rungs if rung[0] == label + ":")
        self.assertEqual(labelled[1], "LD 0")
        self.assertTrue(labelled[2].startswith("ST %M"))
        self.assertEqual(program.metadata["label_anchor_translation_validation"]["inconclusive"], 1)
        self.assertTrue(Machine(program).step({0: True, 1: True})[0])

    def test_terminal_label_stays_a_valid_target_without_changing_retained_output(self):
        lower = Lowerer()
        target = lower.new_label()
        lower.jump(target, "%I0.0")
        lower.assign("%Q0.0", "%I0.1")
        lower.label(target)
        program = self.finish(lower)
        self.assertEqual(program.rungs[-1][0], target + ":")
        machine = Machine(program)
        self.assertEqual(
            [machine.step(v)[0] for v in ({1: 1}, {0: 1}, {}, {0: 1})], [1, 1, 0, 0]
        )

    def test_consecutive_labels_remain_distinct_valid_entry_points(self):
        lower = Lowerer()
        first, second = lower.new_label(), lower.new_label()
        lower.jump(first, "%I0.0")
        lower.jump(second)
        lower.label(first)
        lower.label(second)
        lower.assign("%Q0.0", "%I0.1")
        program = self.finish(lower)
        self.assertEqual(
            {r[0] for r in program.rungs if r[0].startswith("%L")},
            {first + ":", second + ":"},
        )
        machine = Machine(program)
        self.assertEqual(
            [machine.step(v)[0] for v in ({1: 1}, {0: 1}, {0: 1, 1: 1}, {})],
            [1, 0, 1, 0],
        )

    def test_an_anchor_whose_private_value_is_read_is_not_discarded(self):
        lower = Lowerer()
        label = lower.new_label()
        lower.label(label)
        lower.assign("%Q0.0", lower.label_scratch)
        machine = Machine(self.finish(lower))
        machine.memory = [True] * 1024
        self.assertFalse(machine.step({})[0])

    def test_indexed_program_keeps_private_copy_extent_and_label_anchors(self):
        lower = Lowerer(reserved_words={0, 1, 2})
        first = lower.word("i16")
        guard = lower.copy("%I0.0")
        lower.numeric_assign(first, first, guard)
        label = lower.new_label()
        lower.label(label)
        lower.numeric_assign(Number("i16", "%MW2"), Number("i16", "%MW1[%MW0]"))
        lower.assign("%Q0.0", "%S20")
        lower.rung("LD [%MW2=42]", "ST %Q0.1")
        program = self.finish(lower)
        self.assertTrue(self.self_copies(program))
        anchor = next(r for r in program.rungs if r[0] == label + ":")
        self.assertTrue(anchor[-1].startswith("ST %M"))
        machine = Machine(program)
        machine.words[0], machine.words[1], machine.words[3] = 2, 7, 42
        self.assertEqual(machine.step({})[:2], [0, 1])
        self.assertEqual(machine.words[2], 42)

    def test_malformed_anchor_load_is_not_hidden_by_cleanup(self):
        storage = Storage()
        scratch = storage.bit("scratch")
        program = Program([["%L0:", "LD ", "ST " + scratch], ["LD %I0.0", "ST %Q0.0"]])
        with self.assertRaisesRegex(CompileError, "operand|instruction|load|unknown"):
            validate(storage.finalize(program, {}))

    def test_native_memory_edge_history_is_independent_of_label_scratch(self):
        for opcode, expected in (
            ("LDR", [0, 1, 0, 0, 0]),
            ("LDF", [0, 0, 0, 0, 1]),
        ):
            lower = Lowerer()
            value = lower.copy("%I0.0", "edge_source")
            lower.rung(opcode + " " + value, "ST %Q0.0")
            label = lower.new_label()
            lower.label(label)
            lower.assign("%Q0.1", "%I0.1")
            program = self.finish(lower)
            edge = next(rung[0] for rung in program.rungs if rung[0].startswith(opcode + " "))
            scratch = next(rung[-1] for rung in program.rungs if rung[0] == label + ":")
            self.assertNotEqual(edge.split()[1], scratch.split()[1])
            machine = Machine(program)
            # The input is copied during the preceding scan. The label must
            # not clear that copy before the master samples it.
            self.assertEqual(
                [machine.step({0: bit})[0] for bit in (1, 1, 1, 0, 0)],
                expected,
                opcode,
            )


if __name__ == "__main__":
    unittest.main()
