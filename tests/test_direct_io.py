from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from m200.frontend import compile_source
from m200.il import Machine
from m200.io_lowering import initialization
from m200.model import CompileError
from m200.native import run_native
from m200.project import load_project, write_project
from m200.scalar_numeric import Indeterminate
from m200.series_proof import Proof


TEMPLATE = Path(__file__).parent / "fixtures" / "official_tm200ce40t_memory.smbp"


class DirectIO(unittest.TestCase):
    def build(self, body, declarations="", *, expansion=False):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "program.cpp"
        path.write_text("#include <plc.hpp>\n" + declarations + "\nvoid scan(){" + body + "}\n")
        return path, compile_source(path, tm3dq16t=expansion)

    def test_simple_wire_is_one_native_rung(self):
        path, p = self.build("plc::output(0,plc::input(0));")
        self.assertEqual(p.rungs, [["LD %I0.0", "ST %Q0.0"]])
        checks = p.metadata.get("initial_output_reset_elision_translation_validation", {})
        self.assertEqual(checks.get("proved", 0), 1)
        frames = [{"inputs": {"0": x}, "dt_ms": 10} for x in (0, 1, 0)]
        m = Machine(p)
        self.assertEqual(
            [m.step(f["inputs"], 10) for f in frames], run_native(path, frames)
        )

    def test_inconclusive_single_store_proof_keeps_the_run_reset_in_both_modes(self):
        source, _ = self.build("plc::output(0,plc::input(0));")
        for optimize in (False, True):
            with self.subTest(optimize=optimize):
                with patch("m200.io_lowering.prove_series", return_value=Proof("inconclusive", "injected bound")):
                    program = compile_source(source, optimize=optimize)
                self.assertEqual(program.rungs, [["LD %S13", "R %Q0.0"], ["LD %I0.0", "ST %Q0.0"]])
                checks = program.metadata["initial_output_reset_elision_translation_validation"]
                self.assertEqual(checks["inconclusive"], 1)
                vm = Machine(program)
                vm.outputs[0] = True
                self.assertFalse(vm.step({0: False})[0])
                self.assertTrue(vm.step({0: True})[0])
                self.assertTrue(vm.step(timer_event="stop")[0])
                self.assertFalse(vm.step({0: False}, timer_event="run")[0])

    def test_unproved_nomination_retains_reset_after_other_omissions_are_proved(self):
        with patch("m200.io_lowering.initialization", return_value=set()):
            _, program = self.build(
                "plc::output(0,plc::input(0));"
                "if(plc::input(1)) plc::output(1,true);"
            )
        self.assertEqual(program.metadata["io_lowering"]["run_initialization_outputs"], [1])
        checks = program.metadata["initial_output_reset_elision_translation_validation"]
        self.assertEqual((checks["proved"], checks["disproved"]), (1, 1))
        self.assertEqual(checks["counterexamples"][0]["scope"]["run_resets"], (["%Q0.1"], []))
        vm = Machine(program)
        vm.outputs[:2] = [True, True]
        self.assertEqual(vm.step({0: False, 1: False})[:2], [False, False])

    def test_live_evaluation_context_retains_run_initialization(self):
        _, program = self.build(
            "plc::output(0,plc::input(0));",
            "plc::BooleanContext context{false,false};",
        )
        self.assertEqual(program.metadata["io_lowering"]["run_initialization_outputs"], [0])

    def test_live_evaluation_keeps_each_run_reset_separate(self):
        _, program = self.build(
            "plc::output(0,plc::input(0));plc::output(1,plc::input(1));",
            "plc::BooleanContext context{false,false};",
        )
        self.assertEqual(program.rungs[:2], [["LD %S13", "R %Q0.0"], ["LD %S13", "R %Q0.1"]])
        self.assertNotIn("output_reset_translation_validation", program.metadata)

    def test_packed_output_uses_one_assignment_after_initialization(self):
        path, p = self.build("plc::write_output_bits_i16(0,16,plc::read_word(10));")
        self.assertEqual(
            sum(line.startswith("[%Q0.0:16:=") for rung in p.rungs if rung[0] != "LD %S13"
                for line in rung), 1
        )
        self.assertEqual(p.metadata["io_lowering"]["run_initialization_outputs"], list(range(16)))
        self.assertFalse(any(line.startswith("ST %Q") for r in p.rungs for line in r))
        m = Machine(p)
        m.words[10] = 0x8241
        m.outputs = [True] * 16
        self.assertEqual(m.step({}, 10), [bool(0x8241 & (1 << i)) for i in range(16)])

    def test_aligned_compiler_memory_resets_pack_without_touching_neighbor(self):
        path, program = self.build(
            "if(plc::input(0)){a=true;b=true;c=true;}"
            "plc::output(0,a);plc::output(1,b);plc::output(2,c);"
            "plc::output(3,plc::read_m(3));",
            "bool a=false; bool b=false; bool c=false;",
        )
        packed = ["LD %S13", "[%M0:3:=0]"]
        self.assertIn(packed, program.rungs)
        self.assertEqual(program.metadata["memory_reset_translation_validation"]["proved"], 1)
        unoptimized = compile_source(path, optimize=False)
        self.assertNotIn(packed, unoptimized.rungs)
        for bit in range(3):
            self.assertIn(["LD %S13", f"R %M{bit}"], unoptimized.rungs)

        destination = path.with_suffix(".smbp")
        write_project(program, TEMPLATE, destination)
        rebuilt = load_project(destination)
        self.assertIn(packed, rebuilt.rungs)
        for route in (program, rebuilt, unoptimized):
            machine = Machine(route)
            for bit in range(4):
                machine.write(f"%M{bit}", True)
            machine.indeterminate_bits["%M0"] = Indeterminate("unavailable prior image")
            self.assertEqual(machine.step()[:4], [False, False, False, True])
            self.assertEqual(machine.step({0: True})[:4], [True, True, True, True])
            self.assertEqual(machine.step()[:4], [True, True, True, True])
            machine.timer_event("stop")
            machine.timer_event("run")
            self.assertEqual(machine.step()[:4], [False, False, False, True])

    def test_unaligned_compiler_memory_resets_keep_exact_scalar_carriers(self):
        _, program = self.build(
            "plc::output(0,a);plc::output(1,b);plc::output(2,c);"
            "plc::output(3,plc::read_m(0));",
            "bool a=false; bool b=false; bool c=false;",
        )
        for bit in range(1, 4):
            self.assertIn(["LD %S13", f"R %M{bit}"], program.rungs)
        self.assertNotIn("memory_reset_translation_validation", program.metadata)

    def test_same_scan_scalar_and_packed_reads_observe_last_write(self):
        path, p = self.build(
            "plc::output(0,true);plc::write_word(0,plc::read_output_bits_i16(0,16));plc::output(0,false);plc::output(1,plc::output_state(0));plc::output(2,plc::read_word(0)==1);"
        )
        frames = [{"dt_ms": 10}] * 3
        m = Machine(p)
        m.outputs = [True] * 16
        for f, native in zip(frames, run_native(path, frames)):
            self.assertEqual(m.step({}, 10), native)
        self.assertEqual(m.words[0], 1)

    def test_conditional_return_retains_prior_writes_and_initialization(self):
        path, p = self.build("if(plc::input(0))return;plc::output(0,plc::input(1));")
        frames = [
            {"inputs": {"0": a, "1": b}, "dt_ms": 10}
            for a, b in [(1, 1), (0, 1), (1, 0), (0, 0)]
        ]
        m = Machine(p)
        m.outputs[0] = True
        self.assertEqual(
            [m.step(f["inputs"], 10) for f in frames], run_native(path, frames)
        )

    def test_return_keeps_only_the_reset_for_an_output_it_can_skip(self):
        path, program = self.build(
            "plc::output(8,plc::input(1));"
            "if(plc::input(0))return;"
            "plc::output(9,plc::input(2));"
        )
        self.assertEqual(program.metadata["io_lowering"]["run_initialization_outputs"], [9])
        exported = write_project(program, TEMPLATE, path.with_suffix(".smbp"))
        for candidate in (program, exported):
            machine = Machine(candidate)
            self.assertEqual(machine.step({"1": True, "2": True})[8:10], [True, True])
            machine.step({}, 10, "stop")
            self.assertEqual(machine.step({"0": True}, 10, "run")[8:10], [False, False])

    def test_read_before_write_and_toggle_initialize_on_first_scan(self):
        path, p = self.build("plc::output(0,!plc::output_state(0));")
        m = Machine(p)
        m.outputs[0] = True
        frames = [{"dt_ms": 10}] * 4
        self.assertEqual([m.step({}, 10) for _ in frames], run_native(path, frames))

    def test_complementary_output_writes_discharge_the_run_reset(self):
        source, program = self.build(
            "if(plc::input(0)) plc::output(0,true);"
            "if(!plc::input(0)) plc::output(0,false);"
        )
        self.assertEqual(program.rungs, [["LD %I0.0", "S %Q0.0"], ["LDN %I0.0", "R %Q0.0"]])
        self.assertEqual(program.metadata["output_reset_elision_translation_validation"]["proved"], 1)
        self.assertEqual(compile_source(source, optimize=False).rungs[0], ["LD %S13", "R %Q0.0"])

        with patch("m200.io_lowering.prove_series", return_value=Proof("inconclusive", "injected bound")):
            fallback = compile_source(source)
        self.assertIn(["LD %S13", "R %Q0.0"], fallback.rungs)

        reimported = write_project(program, TEMPLATE, source.with_suffix(".smbp"))
        for candidate in (program, reimported):
            m = Machine(candidate)
            m.outputs[0] = True
            m.indeterminate_bits["%Q0.0"] = Indeterminate("unavailable first image")
            self.assertFalse(m.step({0: False})[0])
            self.assertNotIn("%Q0.0", m.indeterminate_bits)
            m.timer_event("stop")
            m.timer_event("run")
            self.assertTrue(m.step({0: True})[0])

    def test_same_scan_read_between_complementary_stores_keeps_the_reset(self):
        _, program = self.build(
            "if(plc::input(0)) plc::output(0,true);"
            "plc::write_bit(\"%M20\",plc::output_state(0));"
            "if(!plc::input(0)) plc::output(0,false);"
        )
        self.assertIn(["LD %S13", "R %Q0.0"], program.rungs)
        report = program.metadata["output_reset_elision_translation_validation"]
        self.assertGreaterEqual(report["disproved"], 1)
        machine = Machine(program)
        machine.outputs[0] = True
        machine.step({0: False})
        self.assertFalse(machine.memory[20])

    def test_expansion_output_reset_can_be_removed_independently_of_the_native_bank(self):
        source, program = self.build(
            "if(plc::input(0)) plc::output(16,true);"
            "if(!plc::input(0)) plc::output(16,false);"
            "if(plc::input(1)) plc::output(15,true);",
            expansion=True,
        )
        self.assertEqual(program.metadata["io_lowering"]["run_initialization_outputs"], [15])
        path = source.with_suffix(".smbp")
        expansion = TEMPLATE.with_name("official_tm200ce40t_tm3dq16t.smbp")
        exported = write_project(program, expansion, path)
        for candidate in (program, exported):
            m = Machine(candidate)
            m.outputs[15:18] = [True] * 3
            self.assertEqual(m.step({0: False, 1: False})[15:18], [False, False, True])
            m.timer_event("stop")
            m.timer_event("run")
            self.assertEqual(m.step({0: True, 1: False})[15:18], [False, True, True])

    def test_packed_overlap_and_partial_write_preserve_other_bits(self):
        path, p = self.build(
            "plc::write_output_bits_i16(0,16,10837);plc::write_output_bits_i16(8,8,plc::read_output_bits_i16(0,8));plc::write_output_bits_i16(0,10,3);plc::write_word(0,plc::read_output_bits_i16(0,16));"
        )
        m = Machine(p)
        frames = [{"dt_ms": 10}] * 3
        self.assertEqual([m.step({}, 10) for _ in frames], run_native(path, frames))
        self.assertEqual(m.words[0], 0x5403)

    def test_conditional_packed_write_preserves_prior_output_image(self):
        path, p = self.build(
            "if(plc::input(0)){plc::write_output_bits_i16(0,16,21845);}plc::write_word(0,plc::read_output_bits_i16(0,16));"
        )
        frames = [{"inputs": {"0": x}, "dt_ms": 10} for x in (0, 1, 0, 1)]
        m = Machine(p)
        m.outputs = [True] * 16
        self.assertEqual(
            [m.step(f["inputs"], 10) for f in frames], run_native(path, frames)
        )
        self.assertEqual(m.words[0], 21845)

    def test_shared_subroutine_output_image_and_early_leaf_return(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "sr.cpp"
        path.write_text(
            '#include <plc.hpp>\nvoid leaf(){plc::output(0,true);if(plc::input(1))return;plc::output(1,true);}plc::Subroutine sr{0,leaf,"leaf",2};void scan(){plc::output(0,false);plc::output(1,false);sr.call(plc::input(0));plc::output(2,plc::output_state(0));}'
        )
        p = compile_source(path)
        m = Machine(p)
        m.outputs[:3] = [True] * 3
        frames = [
            {"inputs": {"0": a, "1": b}, "dt_ms": 10}
            for a, b in [(0, 0), (1, 0), (1, 1), (0, 1)]
        ]
        self.assertEqual(
            [m.step(f["inputs"], 10) for f in frames], run_native(path, frames)
        )

    def test_run_initialization_does_not_touch_undeclared_output_holes(self):
        _, p = self.build("if(plc::input(0))plc::output(3,true);")
        m = Machine(p)
        m.outputs = [True] * 16
        result = m.step({"0": False}, 10)
        self.assertEqual(result, [i != 3 for i in range(16)])
        self.assertEqual(m.step({"0": True}, 10), [True] * 16)

    def test_run_initialization_survives_a_fault_before_output_write(self):
        path, _ = self.build(
            "plc::output(2,plc::input(1));"
            "if(plc::input(0)){plc::div_word(0,1,0);}"
            "plc::output(0,plc::input(1) || plc::read_word(0)==0);"
        )
        for optimize in (False, True):
            with self.subTest(optimize=optimize):
                program = compile_source(path, optimize=optimize)
                self.assertEqual(program.metadata["io_lowering"]["run_initialization_outputs"], [0])
                exported = write_project(program, TEMPLATE, path.with_suffix(".smbp"))
                for variant in (program, exported):
                    machine = Machine(variant)
                    self.assertTrue(machine.step({"0": True, "1": True})[0])
                    machine.step({}, 10, "stop")
                    self.assertTrue(machine.outputs[0])
                    with self.assertRaisesRegex(CompileError, "indeterminate integer result"):
                        machine.step({"1": False}, 10, "run")
                    self.assertFalse(machine.outputs[0])

    def test_known_word_overwrite_before_comparison_allows_reset_elision(self):
        _, program = self.build(
            "plc::write_word(5,0);plc::output(0,plc::read_word(5)==0);"
        )
        self.assertEqual(program.metadata["io_lowering"]["run_initialization_outputs"], [])

    def test_indeterminate_word_does_not_overwrite_the_raw_packed_output_image(self):
        _, program = self.build(
            "if(plc::input(0)){plc::div_word(10,1,0);}"
            "plc::write_output_bits_i16(0,16,plc::read_word(10));"
        )
        machine = Machine(program)
        machine.words[10] = 0xFFFF
        self.assertEqual(machine.step(), [True] * 16)
        machine.step({}, 10, "stop")
        self.assertEqual(machine.step({"0": True}, 10, "run"), [False] * 16)
        with self.assertRaisesRegex(CompileError, "indeterminate integer result"):
            machine.read("%Q0.0", {})

    def test_q_free_timer_can_fault_when_its_preset_is_indeterminate(self):
        _, program = self.build(
            "if(plc::input(0)){plc::div_word(0,1,0);timer.set_preset(plc::read_word(0));}"
            "timer.execute(plc::input(1));plc::output(0,plc::input(2));",
            "plc::Ton timer{0, 10, 2};",
        )
        machine = Machine(program)
        self.assertTrue(machine.step({"0": True, "2": True})[0])
        machine.step({}, 10, "stop")
        with self.assertRaisesRegex(CompileError, "indeterminate integer result"):
            machine.step({"1": True}, 10, "run")
        self.assertFalse(machine.outputs[0])

    def test_q_free_timer_keeps_reset_when_a_runtime_supplies_an_indeterminate_preset(self):
        _, program = self.build(
            "timer.execute(plc::input(0));plc::output(0,plc::input(1));",
            "plc::Ton timer{0, 10, 2};",
        )
        machine = Machine(program)
        self.assertTrue(machine.step({"1": True})[0])
        machine.step({}, 10, "stop")
        machine.write_number("%TM0.P", Indeterminate("retained timer preset"))
        with self.assertRaisesRegex(CompileError, "retained timer preset"):
            machine.step({"0": True}, 10, "run")
        self.assertFalse(machine.outputs[0])

    def test_run_initialization_uses_scalar_resets_for_upper_output_bits(self):
        _, program = self.build(
            "if(plc::input(0)){plc::output(8,true);plc::output(9,true);}"
        )
        self.assertEqual(
            [rung for rung in program.rungs if rung[0] == "LD %S13"],
            [["LD %S13", "R %Q0.8"], ["LD %S13", "R %Q0.9"]],
        )
        machine = Machine(program)
        machine.outputs = [True] * 16
        self.assertEqual(machine.step(), [i not in (8, 9) for i in range(16)])

    def test_potentially_enabled_timer_keeps_resets_before_output_overwrite(self):
        path, optimized = self.build(
            "timer.execute(plc::input(0));"
            "bool done = timer.update(plc::input(1));"
            "plc::output(0, done);plc::output(1, plc::output_state(0));",
            "plc::Ton timer{0, 10, 2};",
        )
        conservative = compile_source(path, optimize=False)
        for program in (optimized, conservative):
            self.assertEqual(program.metadata["io_lowering"]["run_initialization_outputs"], [0, 1])
            self.assertEqual(len(program.rungs), len(program.metadata["rung_origins"]))

        frames = [
            {"inputs": {"0": a, "1": b}, "dt_ms": dt}
            for a, b, dt in ((1, 0, 100), (0, 1, 10), (1, 1, 10), (1, 1, 10), (0, 0, 10))
        ]
        expected = run_native(path, frames)
        for program in (optimized, conservative):
            machine = Machine(program)
            machine.outputs[:2] = [True, True]
            self.assertEqual([machine.step(f["inputs"], f["dt_ms"]) for f in frames], expected)

    def test_provably_disabled_ton_does_not_need_a_valid_preset(self):
        _, program = self.build(
            "timer.execute(false);plc::output(0,plc::input(1));",
            "plc::Ton timer{0, 10, 2};",
        )
        self.assertEqual(program.metadata["io_lowering"]["run_initialization_outputs"], [])
        machine = Machine(program)
        machine.write_number("%TM0.P", Indeterminate("retained timer preset"))
        self.assertTrue(machine.step({"1": True})[0])

    def test_timer_input_observation_preserves_run_initialization(self):
        path, program = self.build(
            "bool done = timer.update(plc::output_state(0));"
            "plc::output(0, plc::input(0));plc::output(1, done);",
            "plc::Ton timer{0, 10, 0};",
        )
        self.assertEqual(program.metadata["io_lowering"]["run_initialization_outputs"], [0])
        machine = Machine(program)
        machine.outputs[:2] = [True, True]
        frames = [{"inputs": {"0": value}} for value in (True, True, False, False)]
        self.assertEqual([machine.step(f["inputs"]) for f in frames], run_native(path, frames))
        machine.outputs[0] = True
        machine.timer_event("stop")
        machine.timer_event("run")
        self.assertEqual(machine.step({"0": True})[:2], [True, False])

    def test_output_reset_proof_retains_unrecognized_or_observing_blocks(self):
        write = ["LD %I0.0", "ST %Q0.0"]
        for block in (
            ["BLK %TM0", "LD %Q0.0", "IN", "END_BLK"],
            ["BLK %TM0", "LD %M0", "IN", "OUT_BLK", "LD Q", "ST %Q0.1", "END_BLK"],
            ["BLK %TM0", "LD %M0", "IN", "OUT_BLK", "LD Q", "JMPC %L0", "END_BLK"],
            ["BLK %TM1", "LD %M0", "IN", "END_BLK"],
            ["BLK %R0", "LD %M0", "R", "LD %M1", "I", "LD %M2", "O", "END_BLK"],
        ):
            with self.subTest(block=block):
                self.assertEqual(initialization([block, write], [0], ton_indices={0}), {0})

    def test_run_reset_proof_tracks_physical_words_across_overlapping_copies(self):
        compare = ["LD [%MD0=0]", "ST %Q0.0"]
        initialize_word = ["LD 1", "[%MW0:=0]"]
        initialize_dword = ["LD 1", "[%MD0:=0]"]
        possibly_indeterminate = ["LD %I0.0", "[%MW1:=%MW2]"]
        self.assertEqual(initialization([initialize_word, compare], {0}), {0})
        self.assertEqual(initialization([initialize_dword, compare], {0}), set())
        self.assertEqual(
            initialization([initialize_dword, possibly_indeterminate, compare], {0}), {0}
        )

    def test_run_reset_proof_joins_only_definitions_present_on_every_forward_path(self):
        branch = [
            ["LD %I0.0", "JMPC %L0"],
            ["LD 1", "[%MW0:=1]"],
            ["LD 1", "JMPC %L1"],
            ["%L0:", "LD 1", "[%MW0:=0]"],
            ["%L1:", "LD [%MW0=0]", "ST %Q0.0"],
        ]
        self.assertEqual(initialization(branch, {0}), set())
        branch[3] = ["%L0:", "LD 0", "[%MW0:=0]"]
        self.assertEqual(initialization(branch, {0}), {0})

    def test_backward_branch_keeps_resets_for_outputs_not_yet_synchronized(self):
        rungs = [
            ["%L0:", "LD %I0.0", "ST %Q0.0"],
            ["LD %I0.1", "JMPC %L0"],
            ["LD 1", "ST %Q0.1"],
        ]
        self.assertEqual(initialization(rungs, {0, 1}), {1})
        rungs[1][0] = "LD 0"
        self.assertEqual(initialization(rungs, {0, 1}), set())


if __name__ == "__main__":
    unittest.main()
