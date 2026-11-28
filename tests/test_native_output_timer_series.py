"""Share one load across ordered packed output and timer-value destinations."""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from examples.compiler_reliability import compare_ladder
from m200.cli import build_artifacts
from m200.frontend import compile_source
from m200.il import Machine
from m200.ladder_lowering import NATIVE_XOR_TIMER_PROOFS, lower_proved_xor_timer, normalize
from m200.model import CompileError, Program, Timer
from m200.project import load_project, write_project
from m200.series_proof import Proof, prove_series
from m200.timer_xml import XOR_TIMER_LEVEL


FIXTURES = Path(__file__).parent / "fixtures"
FEEDBACK = FIXTURES.parents[1] / "examples/compiler_reliability/feedback/feedback.cpp"
TEMPLATE = FIXTURES / "official_tm200ce40t_timer_10ms.smbp"
EDITOR_SAVED = FIXTURES / "official_tm200ce40t_output_timer_series.smbp"
MOVE = "[%Q0.0:4:=%M0:4]"
TIMER0 = "[%MW70:=%TM0.V]"
TIMER1 = "[%MW71:=%TM1.V]"
TIMER2 = "[%MW72:=%TM2.V]"
ORIGINAL = [["LD 1", MOVE], ["LD 1", "OPER " + TIMER0, "OPER " + TIMER1, TIMER2]]
PACKED_SERIES = [["LD 1", "OPER " + MOVE, "OPER " + TIMER0, "OPER " + TIMER1, TIMER2]]
XOR_LATCH = ["LD %M0", "XOR %M1", "ST %M3"]
FUSED_TON = ["BLK %TM2", "LD %M0", "XOR %M1", "IN", "OUT_BLK", "LD Q", "ST %M3", "END_BLK"]


class NativeOutputTimerSeriesTests(unittest.TestCase):
    def test_feedback_xor_ton_is_proved_in_the_default_and_optional_profiles(self):
        compiled = compile_source(FEEDBACK)
        index = compiled.rungs.index(XOR_LATCH)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for mode in (None, "memory"):
                with self.subTest(mode=mode):
                    project = write_project(compiled, TEMPLATE, root / "ordinary.smbp", optimization=mode)
                    self.assertEqual(project.rungs, [*compiled.rungs[:index], FUSED_TON, *compiled.rungs[index + 2:]])
                    self.assertEqual(project.metadata[NATIVE_XOR_TIMER_PROOFS]["proved"], 1)
            output = root / "scan"
            report = build_artifacts(compiled, output, TEMPLATE, smbp_optimization="scan")
            self.assertEqual(report["metadata"][NATIVE_XOR_TIMER_PROOFS], {
                "proved": 1, "rungs_removed": 1, "instructions_removed": 2,
            })
            path = output / "program.smbp"
            project = load_project(path)
            self.assertEqual(project.rungs, [*compiled.rungs[:index], FUSED_TON, *compiled.rungs[index + 2:]])
            mapping = json.loads((output / "source-map.json").read_text())
            self.assertEqual(mapping["smbp"]["master"]["rungs"][index]["origins"],
                             [compiled.metadata["rung_origins"][index]])

            tree = ET.parse(path)
            node = list(tree.iter("RungEntity"))[index]
            xor = next(e for e in node.findall("LadderElements/LadderEntity") if e.findtext("ElementType") == "Xor")
            self.assertEqual([xor.findtext(tag) for tag in ("Descriptor", "Row", "Column", "ChosenConnection")],
                             ["%M1", "0", "1", "Left, Right"])
            xor.find("Descriptor").text = "%M0"
            corrupted = root / "xor-mismatch.smbp"
            tree.write(corrupted, encoding="utf-8")
            with self.assertRaisesRegex(CompileError, "Timer XOR graph does not match"):
                load_project(corrupted)

    def test_xor_ton_checks_ownership_next_scan_definition_and_proof(self):
        prefix = ["LD %I0.0", "ST %M3"]
        timer = ["BLK %TM2", "LD %M3", "IN", "OUT_BLK", "LD Q", "ST %M3", "END_BLK"]
        output = ["LD %M3", "ST %Q0.1"]
        program = Program([prefix, XOR_LATCH, timer, output], timers={2: Timer("TON", 50)})
        candidate = lower_proved_xor_timer(program, XOR_TIMER_LEVEL, owned_bits={3})
        self.assertEqual(candidate.rungs, [prefix, FUSED_TON, output])
        self.assertIs(lower_proved_xor_timer(program, XOR_TIMER_LEVEL), program)
        self.assertIs(lower_proved_xor_timer(program, "FunctLevelMan20_0", owned_bits={3}), program)
        for earlier in (["LD %M3", "ST %Q0.0"], ["LD 1", "[%MW0:=%M0:4]"],
                        ["LDR %M3", "ST %Q0.0"], ["LD %I0.0", "JMPC %L0"]):
            with self.subTest(earlier=earlier):
                rungs = [earlier, prefix, XOR_LATCH, timer, output]
                if earlier[-1].startswith("JMPC"):
                    rungs[2] = ["%L0:", *XOR_LATCH]
                unsafe = Program(rungs, timers=program.timers)
                self.assertIs(lower_proved_xor_timer(unsafe, XOR_TIMER_LEVEL, owned_bits={3}), unsafe)
        for config in (Timer("TOF", 50), Timer("TON", 50, retentive=True), Timer("TON", 50, dynamic_preset=True)):
            with self.subTest(config=config):
                unsafe = Program(program.rungs, timers={2: config})
                self.assertIs(lower_proved_xor_timer(unsafe, XOR_TIMER_LEVEL, owned_bits={3}), unsafe)
        with patch("m200.ladder_lowering.prove_series", return_value=Proof("inconclusive", "test budget")):
            fallback = lower_proved_xor_timer(program, XOR_TIMER_LEVEL, owned_bits={3})
        self.assertEqual(fallback.rungs, program.rungs)
        self.assertEqual(fallback.metadata[NATIVE_XOR_TIMER_PROOFS], {
            "inconclusive": 1, "first_inconclusive": "test budget",
        })

    def test_export_preserves_source_locations_when_an_il_timer_is_normalized(self):
        expanded = ["%L0:", "BLK %TM2", "LD %M0", "XOR %M1", "IN",
                    "OUT_BLK", "LD Q", "ST %M3", "END_BLK"]
        direct = ["%L1:", "LD %M3", "ST %Q0.0"]
        sources = [{"file": "source.cpp", "line": n, "column": 1} for n in range(1, 13)]
        program = Program([expanded, direct], timers={2: Timer("TON", 50)}, metadata={
            "rung_origins": [
                {**sources[0], "instruction_origins": sources[:9]},
                {**sources[9], "instruction_origins": sources[9:]},
            ],
        })
        with TemporaryDirectory() as folder:
            path = Path(folder) / "normalized.smbp"
            mapping = {}
            exported = write_project(program, TEMPLATE, path, source_mapping=mapping)
            plain = Program(program.rungs, timers=program.timers)
            self.assertEqual(exported.rungs, write_project(plain, TEMPLATE, path).rungs)
        origins = normalize(program).metadata["rung_origins"]
        self.assertEqual(exported.rungs[-1], direct)
        self.assertEqual(origins[-1], program.metadata["rung_origins"][-1])
        self.assertTrue(any("BLK %TM2" in rung for rung in exported.rungs))
        self.assertEqual({item["line"] for rung in mapping["master"]["rungs"][:-1]
                          for item in rung["origins"] if "line" in item}, set(range(1, 10)))

    def test_shared_load_preserves_packed_read_fault_and_ordered_diagnostics(self):
        proof = prove_series(ORIGINAL, PACKED_SERIES)
        self.assertEqual(proof.status, "proved", proof)
        reverse = [["LD 1", "OPER " + TIMER0, "OPER " + MOVE, "OPER " + TIMER1, TIMER2]]
        proof = prove_series(ORIGINAL, reverse, known_bits=["%M0", "%M1", "%M2"])
        self.assertEqual((proof.status, proof.reason), ("disproved", "final word image changes"), proof)
        self.assertEqual(proof.counterexample["original"]["fault"], "%M3")
        self.assertEqual(proof.counterexample["candidate"]["fault"], "%M3")
        self.assertFalse(proof.counterexample["original"]["writes"])
        self.assertTrue(proof.counterexample["candidate"]["writes"])

    def test_editor_originated_rung_updates_packed_output_and_all_diagnostics(self):
        metadata = json.loads(EDITOR_SAVED.with_suffix(".provenance.json").read_text())
        self.assertEqual(sha256(EDITOR_SAVED.read_bytes()).hexdigest(), metadata["sha256"])
        project = load_project(EDITOR_SAVED)
        self.assertEqual(project.rungs[metadata["rung_index"]], metadata["rung"])
        vm = Machine(project)
        for mask, expected in ((0, 0), (128, 0), (133, 5), (149, 21), (165, 37),
                               (197, 69), (255, 127), (128, 0)):
            inputs = {pin: bool(mask & (1 << pin)) for pin in range(8)}
            for _ in range(10):
                outputs = vm.step(inputs, 50)
            self.assertEqual(sum(bit << index for index, bit in enumerate(outputs)), expected)

    def test_current_and_legacy_templates_keep_every_source_location(self):
        compiled = compile_source(FEEDBACK)
        self.assertEqual(compiled.rungs[-1:], PACKED_SERIES)
        origin = compiled.metadata["rung_origins"][-1]
        self.assertEqual([location["line"] for location in origin["coalesced_origins"]], list(range(39, 46)))
        self.assertEqual([location["line"] for location in origin["instruction_origins"]], [39, 39, 43, 44, 45])
        with TemporaryDirectory() as folder:
            root = Path(folder)
            native = root / "latest.smbp"
            self.assertEqual(write_project(compiled, TEMPLATE, native).rungs[-1:], PACKED_SERIES)
            native_last = list(ET.parse(native).iter("RungEntity"))[-1].findtext("MainComment", "")
            self.assertTrue(all(f"feedback.cpp:{line}:" in native_last for line in range(39, 46)))

            template = ET.parse(TEMPLATE)
            template.getroot().find("ManagementLevel").text = "FunctLevelMan7_0"
            legacy_template = root / "level4-template.smbp"
            template.write(legacy_template, encoding="utf-8")
            legacy = root / "legacy.smbp"
            self.assertEqual(write_project(compiled, legacy_template, legacy).rungs[-4:],
                             [["LD 1", operation] for operation in (MOVE, TIMER0, TIMER1, TIMER2)])
            comments = [rung.findtext("MainComment", "") for rung in ET.parse(legacy).iter("RungEntity")][-4:]
            self.assertTrue(all(f"feedback.cpp:{line}:" in comments[0] for line in range(39, 43)))
            self.assertTrue(all(f"feedback.cpp:{line}:" in comment for line, comment in zip(range(43, 46), comments[1:])))

    def test_build_source_map_matches_emitted_rungs_after_legacy_expansion(self):
        compiled = compile_source(FEEDBACK)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            template = ET.parse(TEMPLATE)
            template.getroot().find("ManagementLevel").text = "FunctLevelMan7_0"
            legacy_template = root / "level4-template.smbp"
            template.write(legacy_template, encoding="utf-8")
            for name, profile, tail_locations in (
                ("current", TEMPLATE, [list(range(39, 46))]),
                ("legacy", legacy_template, [list(range(39, 43)), [43], [44], [45]]),
            ):
                with self.subTest(profile=name):
                    out = root / name
                    build_artifacts(compiled, out, profile)
                    mapping = json.loads((out / "source-map.json").read_text())
                    self.assertEqual(len(mapping["rungs"]), len(compiled.rungs))
                    smbp = mapping["smbp"]["master"]
                    section = ET.parse(out / "program.smbp").find(".//Pous/ProgramOrganizationUnits")
                    self.assertEqual(smbp["section_number"], int(section.findtext("SectionNumber")))
                    self.assertEqual([(rung["rung"], rung["name"], rung["label"]) for rung in smbp["rungs"]],
                                     [(i, node.findtext("Name"), node.findtext("Label", ""))
                                      for i, node in enumerate(section.findall("Rungs/RungEntity"))])
                    self.assertEqual([[origin["line"] for origin in rung["origins"] if "line" in origin]
                                      for rung in smbp["rungs"][-len(tail_locations):]], tail_locations)

    def test_benchmark_counts_real_editor_coordinates_and_excludes_wire_elements(self):
        first = {"file": "source.cpp", "line": 4, "column": 7}
        second = {"file": "source.cpp", "line": 6, "column": 1}
        program = Program([["LD %I0.0", "ST %Q0.0"], ["LD %I0.1", "ST %Q0.1"]], metadata={
            "rung_origins": [{**first, "coalesced_origins": [first, second]}, {"generated": "example"}],
        })
        with TemporaryDirectory() as folder:
            output = Path(folder) / "project.smbp"
            write_project(program, TEMPLATE, output)
            self.assertEqual(compare_ladder.editor_structure(output), {
                "physical_rungs": 2,
                "logic_elements": 4,
                "peak_logic_elements_per_rung": 2,
                "jump_instructions": 0,
                "rungs_with_source_references": 1,
                "largest_rung_source_reference_count": 2,
            })

    def test_benchmark_distinguishes_sampled_peak_from_completed_mast_bound(self):
        program = Program([
            ["LD %I0.0", "JMPC %L0"],
            ["LD 1", "[%MW20:=42]"],
            ["LD 1", "[%MW21:=43]"],
            ["%L0:", "LD 1", "ST %Q0.0"],
        ])
        with TemporaryDirectory() as folder:
            output = Path(folder) / "forward-branch.smbp"
            write_project(program, TEMPLATE, output)
            for frame, mask, count, completed, reached in (
                ({"inputs": {"0": True}}, 1, 4, 1, False),
                ({"inputs": {"0": False}}, 1, 8, 1, True),
                ({"timer_event": "stop"}, 0, 0, 0, False),
            ):
                with self.subTest(frame=frame):
                    result = compare_ladder.measure(output, [frame], [{"label": "test", "mask": mask, "words": {}}])
                    self.assertEqual(result["peak_executed_il"], count)
                    self.assertEqual(result["completed_mast_scan_il"], {
                        "structural_upper_bound": 8,
                        "completed_scans_in_trace": completed,
                        "sampled_peak_attains_bound": reached,
                    })

            faulting = Program([
                ["LD 1", "[%MW20:=1 / %MW21]"],
                ["LD [%MW20=0]", "ST %Q0.0"],
            ])
            write_project(faulting, TEMPLATE, output)
            with self.assertRaisesRegex(CompileError, "integer division by zero"):
                compare_ladder.measure(output, [{}], [{"label": "faulting", "mask": 0, "words": {}}])

    def test_mast_bound_counts_early_end_and_leaves_back_edges_unresolved(self):
        early_exit = Program([
            ["LD %I0.0", "ENDC", "LD 1", "ST %Q0.0"],
            ["LD 1", "ST %Q0.1"],
        ])
        for value, count in ((True, 2), (False, 6)):
            machine = Machine(early_exit)
            self.assertEqual(compare_ladder.completed_mast_il_bound(machine), 6)
            machine.step({0: value})
            self.assertEqual(machine.last_scan_instructions, count)
        back_edge = Program([
            ["%L0:", "LD %I0.0", "JMPC %L0"],
            ["LD 1", "ST %Q0.0"],
        ])
        machine = Machine(back_edge)
        machine.step({0: False})
        self.assertEqual(machine.last_scan_instructions, 4)
        self.assertIsNone(compare_ladder.completed_mast_il_bound(machine))

    def test_mast_bound_resolves_literal_conditional_jump_direction(self):
        for opcode in ("JMPC", "JMPCN"):
            for load in ("LD", "LDN"):
                for literal in ("0", "1"):
                    takes_jump = ((literal == "1") != (load == "LDN")) == (opcode == "JMPC")
                    with self.subTest(opcode=opcode, load=load, literal=literal):
                        jump = [f"{load} {literal}", f"{opcode} %L0"]
                        machine = Machine(Program([
                            jump,
                            ["LD 1", "ST %M0"],
                            ["%L0:", "LD 1", "ST %Q0.0"],
                        ]))
                        machine.step()
                        bound = 4 if takes_jump else 6
                        self.assertEqual(machine.last_scan_instructions, bound)
                        self.assertEqual(compare_ladder.completed_mast_il_bound(machine), bound)

                        backward = Machine(Program([["%L0:", *jump], ["LD 1", "ST %Q0.0"]]))
                        self.assertEqual(compare_ladder.completed_mast_il_bound(backward), None if takes_jump else 4)

        unknown = Machine(Program([
            ["LD 1", "AND %I0.0", "JMPC %L0"],
            ["LD 1", "ST %M0"],
            ["%L0:", "LD 1", "ST %Q0.0"],
        ]))
        self.assertEqual(compare_ladder.completed_mast_il_bound(unknown), 7)

    def test_invalid_mapping_sink_preserves_an_existing_project(self):
        with TemporaryDirectory() as folder:
            output = Path(folder) / "project.smbp"
            write_project(Program([["LD 1", "ST %Q0.0"]]), TEMPLATE, output)
            previous = output.read_bytes()
            with self.assertRaisesRegex(CompileError, "source mapping output must be a dictionary"):
                write_project(Program([["LD 0", "ST %Q0.0"]]), TEMPLATE, output,
                              source_mapping=MappingProxyType({}))
            self.assertEqual(output.read_bytes(), previous)

    def test_inconclusive_proof_keeps_separate_pack_and_timer_groups(self):
        def keep_split(original, candidate, **scope):
            if candidate == PACKED_SERIES:
                return Proof("inconclusive", "forced output and timer proof limit")
            return prove_series(original, candidate, **scope)

        with patch("m200.emission_cleanup.prove_series", side_effect=keep_split):
            program = compile_source(FEEDBACK)
        self.assertEqual(program.rungs[-2:], ORIGINAL)
        self.assertEqual(program.metadata["output_timer_series_translation_validation"]["inconclusive"], 1)
