"""Digital expansion, proven using the offline Machine Expert Basic fixture."""

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from m200.check import check_source
from m200.cli import main
from m200.frontend import compile_source
from m200.il import Machine
from m200.model import CompileError, Program, ScanFailure
from m200.project import load_project, write_project
from m200.series_proof import Proof

FIXTURES = Path(__file__).parent / "fixtures"
NATIVE = FIXTURES / "official_tm200ce40t_memory.smbp"
EXPANSION = FIXTURES / "official_tm200ce40t_tm3dq16t.smbp"
HARDWARE = "HardwareConfiguration"


def cli(*args):
    out, error = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(error):
        status = main([str(v) for v in args])
    return status, out.getvalue(), error.getvalue()


class ExpansionTests(unittest.TestCase):
    def check_expansion_trace(self, source, frames, expected):
        path = source.with_name("expected.json")
        self.assertEqual(len(frames), len(expected))
        path.write_text(json.dumps([{"mask": mask, "label": label} for label, mask in expected]))
        result = check_source(source, frames, template=EXPANSION, expect=path,
                              compare_unoptimized=True)
        self.assertEqual(result["frames"], len(frames))
        self.assertTrue(result["expected_trace"])
        self.assertTrue(result["generated_smbp_vs_il"])
        self.assertTrue(result["frontend_optimization_comparison"])

    def test_official_fixture_imports_with_32_digital_outputs(self):
        provenance = json.loads(EXPANSION.with_suffix(".provenance.json").read_text())
        self.assertEqual(hashlib.sha256(EXPANSION.read_bytes()).hexdigest(), provenance["sha256"])
        self.assertEqual(Machine(load_project(EXPANSION)).step(), [False] * 32)
        self.assertEqual(Machine(load_project(NATIVE)).step(), [False] * 16)

    def test_cli_writes_using_the_template_snapshot_that_selected_the_profile(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            template = root / "template.smbp"
            template.write_bytes(EXPANSION.read_bytes())
            source = root / "show.cpp"
            source.write_text('#include "plc.hpp"\nvoid scan() { plc::output(31, true); }\n')
            out = root / "out"

            def compile_after_template_replacement(*args, **kwargs):
                template.write_bytes(NATIVE.read_bytes())
                return compile_source(*args, **kwargs)

            with patch("m200.cli.compile_source", side_effect=compile_after_template_replacement):
                status, _, error = cli("compile", source, "--template", template, "-o", out)

            self.assertEqual(status, 0, error)
            self.assertEqual(Machine(load_project(out / "program.smbp")).step(), [False] * 31 + [True])

    def test_writer_returns_the_validated_serialized_program(self):
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "written.smbp"
            # Writer canonicalizes the local negated literal contact to native LD 1.
            input_program = Program([["LDN 0", "ST %Q0.0"]], tm3dq16t=True)
            written = write_project(input_program, EXPANSION, destination)
            self.assertIsInstance(written, Program)
            self.assertEqual(written.rungs, [["LD 1", "ST %Q0.0"]])
            self.assertEqual(written.as_dict(), load_project(destination).as_dict())

    def test_packed_expansion_write_drives_all_channels_and_preserves_native_bank(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, out, trace = root / "packed.cpp", root / "out", root / "trace.json"
            source.write_text("""#include "plc.hpp"
void scan() {
    plc::i16 pattern = 21845;
    if (plc::input(0)) pattern = -21846;
    plc::write_output_bits_i16(16, 16, pattern);
    plc::output(3, true);
    plc::output(6, plc::output_state(16));
    plc::output(7, plc::output_state(31));
}
""")
            frames = [{}, {"0": True}, {}]
            trace.write_text(json.dumps([{"inputs": row} for row in frames]))
            status, _, error = cli("compile", source, "--template", EXPANSION, "-o", out)
            self.assertEqual(status, 0, error)
            program = load_project(out / "program.smbp")
            packed = [line for rung in program.rungs for line in rung if line.startswith("[%Q1.0:16:=")]
            self.assertEqual(len(packed), 1)
            machine = Machine(program)
            masks = [
                sum(1 << i for i, bit in enumerate(machine.step(row)) if bit)
                for row in frames
            ]
            self.assertEqual(masks, [0x55550048, 0xAAAA0088, 0x55550048])
            status, _, error = cli("check", source, "--template", EXPANSION, "--trace", trace)
            self.assertEqual(status, 0, error)

    def test_packed_expansion_address_requires_the_exact_supported_profile(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "packed.cpp"
            for options, statement in [
                ({"tm3dq16t": False}, "plc::write_output_bits_i16(16,16,0);"),
                ({"tm3dq16t": True}, "plc::write_output_bits_i16(8,16,0);"),
                ({"tm3dq16t": True}, "plc::write_output_bits_i16(16,8,0);"),
            ]:
                with self.subTest(options=options, statement=statement):
                    source.write_text(f'#include "plc.hpp"\nvoid scan(){{{statement}}}\n')
                    with self.assertRaises(CompileError):
                        compile_source(source, **options)
            with self.assertRaises(CompileError):
                Machine(Program([["LD 1", "[%Q1.0:16:=0]"]]))

    def test_all_expansion_channels_are_independent_and_mix_with_rotated_native_outputs(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "banks.cpp"
            lines = [
                '#include <plc.hpp>', 'void scan(){',
                '    bool local = plc::input(16);', '    bool expansion = plc::input(17);',
            ]
            for channel in range(16):
                native_input = (channel + 1) % 16
                lines.append(f"    plc::output({channel}, local && plc::input({native_input}));")
                lines.append(f'    plc::write_bit("%Q1.{channel}", expansion && plc::input({channel}));')
            source.write_text("\n".join([*lines, "}", ""]))

            cases = [(f"isolated-Q1.{channel}", 1 << channel, False, True) for channel in range(16)]
            cases.extend((f"isolated-Q0.{channel}", 1 << ((channel + 1) % 16), True, False)
                         for channel in range(16))
            cases.extend((f"both-banks-{pattern:04x}", pattern, True, True)
                         for pattern in (0, 1, 0x8000, 0x5555, 0xAAAA, 0xFFFF, 0))
            frames, expected = [], []
            for label, pattern, local, expansion in cases:
                inputs = {str(bit): True for bit in range(16) if pattern & (1 << bit)}
                inputs.update({"16": local, "17": expansion})
                frames.append({"inputs": inputs})
                rotated = (pattern >> 1) | ((pattern & 1) << 15)
                expected.append((label, (rotated if local else 0) | (pattern << 16 if expansion else 0)))
            self.check_expansion_trace(source, frames, expected)

    def test_packed_expansion_and_individual_writes_keep_source_order_across_banks(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "packed-order.cpp"
            source.write_text('''#include <plc.hpp>
void scan(){
    plc::i16 pattern = 0;
    if(plc::input(0)) { pattern = -32768; }
    if(plc::input(1)) { pattern = 21845; }
    if(plc::input(2)) { pattern = -21846; }
    if(plc::input(3)) { pattern = -1; }
    plc::write_output_bits_i16(0,16,23130);
    if(plc::input(5)) { plc::output(16,true); plc::output(31,true); }
    plc::write_output_bits_i16(16,16,pattern);
    bool before_first = plc::output_state(16);
    bool before_last = plc::read_bit("%Q1.15");
    if(plc::input(4)) {
        plc::set_bit("%Q1.0",true);
        plc::reset_bit("%Q1.15",true);
    }
    plc::output(0,before_first);
    plc::output(15,before_last);
    plc::output(1,plc::output_state(16));
    plc::output(14,plc::output_state(31));
}
''')
            frames, expected = [], []
            patterns = (0, 0x8000, 0x5555, 0xAAAA, 0xFFFF)
            mirrored = (1 << 0) | (1 << 1) | (1 << 14) | (1 << 15)
            for inputs in range(64):
                frames.append({"inputs": {str(bit): True for bit in range(6) if inputs & (1 << bit)}})
                before = patterns[(inputs & 15).bit_length()]
                after = (before | 1) & 0x7FFF if inputs & 16 else before
                native = 0x5A5A & ~mirrored
                native |= (before & 0x8001) | ((after & 1) << 1) | ((after & 0x8000) >> 1)
                expected.append((f"packed-order-{inputs:02x}", native | (after << 16)))
            self.check_expansion_trace(source, frames, expected)

    def test_both_banks_resume_with_implicit_or_explicit_output_initialization(self):
        frames = [
            {},
            {"inputs": {"0": True}},
            {"inputs": {"0": True}, "timer_event": "stop", "dt_ms": 200},
            {"inputs": {"0": True}, "timer_event": "run"},
            {"inputs": {"0": True}},
            {},
            {"inputs": {"0": True}},
            {"inputs": {"0": True, "1": True}},
        ]
        expected = [
            ("first-run-idle", 0),
            ("fresh-start", 0xFFFF8001),
            ("local-stop-image-retained", 0xFFFF8001),
            ("run-resets-both-banks-with-start-held", 0),
            ("held-start-remains-idle", 0),
            ("release-start", 0),
            ("fresh-start-after-run", 0xFFFF8001),
            ("clear-last-expansion-bit-and-mirror", 0x7FFF8000),
        ]
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "restart.cpp"
            for mode, reset in (
                ("implicit", ""),
                ("explicit", "if(plc::system(13)){plc::output(15,false);"
                             "plc::write_output_bits_i16(16,16,0);}"),
            ):
                with self.subTest(mode=mode):
                    source.write_text('#include <plc.hpp>\nvoid scan(){\n' + reset + '''
    if(plc::input_rising(0)) {
        plc::output(15,true);
        plc::write_output_bits_i16(16,16,-1);
    }
    if(plc::input(1)) { plc::reset_bit("%Q1.15",true); }
    plc::output(0,plc::output_state(31));
}
''')
                    self.check_expansion_trace(source, frames, expected)

    def test_global_scalar_and_array_state_maps_to_expansion_across_local_lifecycle(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "restart-state.cpp"
            source.write_text('''#include <plc.hpp>
bool active = true;
plc::i16 count = 5;
plc::i16 values[2] = {7,9};
void scan(){
    if(plc::input(0)) {
        active = !active;
        count = plc::add_i16(count,1);
        values[0] = plc::add_i16(values[0],2);
        values[1] = plc::sub_i16(values[1],1);
    }
    plc::output(15,active);
    plc::output(16,count == 5);
    plc::output(17,count == 6);
    plc::output(30,values[0] == 7);
    plc::output(31,values[1] == 9);
}
''')
            frames = [
                {}, {"inputs": {"0": True}}, {"timer_event": "power_off", "dt_ms": 1000},
                {"timer_event": "warm_restart"}, {"timer_event": "cold_restart"},
                {"timer_event": "stop"}, {"timer_event": "run"}, {"inputs": {"0": True}},
            ]
            initialized, changed = 0xC0018000, 0x00020000
            expected = [
                ("global-initial-values", initialized), ("global-state-changed", changed),
                ("stopped-local-image-retained", changed), ("timer-only-warm-restart", changed),
                ("timer-only-cold-restart", changed), ("stop-retains-changed-image", changed),
                ("run-reinitializes-source-state", initialized), ("global-state-changes-again", changed),
            ]
            self.check_expansion_trace(source, frames, expected)

    def test_indeterminate_expansion_pack_preserves_partial_output_quality_on_fault(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "packed-fault.cpp"
            source.write_text('''#include <plc.hpp>
void scan(){
    plc::output(0,true);
    if(plc::input(0)) {
        plc::div_word(120,1,0);
        plc::write_output_bits_i16(16,16,plc::read_word(120));
        plc::output(16,true);
        plc::output(15,plc::output_state(31));
        plc::output(1,true);
    } else {
        plc::write_output_bits_i16(16,16,-32768);
    }
}
''')
            frames = [{}, {"inputs": {"0": True}}]
            with self.assertRaises(ScanFailure) as raised:
                check_source(source, frames, template=EXPANSION, watch_words=(120,),
                             compare_unoptimized=True)
            self.assertEqual(raised.exception.scan, 2)
            fault = raised.exception.observations
            self.assertTrue(fault["local_faults_match"])
            for route in ("generated IL", "generated SMBP", "IL without frontend optimizations",
                          "SMBP without frontend optimizations"):
                row = fault["routes"][route]
                self.assertEqual(row["status"], "failed")
                observed = row["outputs"]
                self.assertEqual(observed["%Q0.0"], {"raw": True, "quality": "known"})
                self.assertEqual(observed["%Q0.1"], {"raw": False, "quality": "known"})
                self.assertEqual(observed["%Q0.15"], {"raw": False, "quality": "known"})
                self.assertEqual(observed["%Q1.0"], {"raw": True, "quality": "known"})
                self.assertEqual(observed["%Q1.14"], {"raw": False, "quality": "indeterminate"})
                self.assertEqual(observed["%Q1.15"], {"raw": True, "quality": "indeterminate"})
                self.assertEqual(row["words"]["%MW120"]["unknown_mask"], 65535)
            self.assertEqual(fault["routes"]["original C++"]["status"], "aborted")
            self.assertIsNone(fault["routes"]["original C++"]["outputs"])

    def test_packed_output_diagnostic_distinguishes_lowering_and_profile_limits(self):
        cases = (
            (True, 8, 16, ("channels 8..23", "%Q0 and %Q1", "one bank per packed operation")),
            (True, 16, 8, ("%Q1.0:8", "compiler", "use %Q1.0:16")),
            (False, 8, 16, ("channels 8..23", "requires TM3DQ16T", "channels 0..15")),
            (True, 32, 8, ("channels 32..39", "outside", "channels 0..31")),
        )
        with tempfile.TemporaryDirectory() as output:
            source = Path(output) / "packed.cpp"
            for expansion, first, count, details in cases:
                with self.subTest(expansion=expansion, first=first, count=count):
                    source.write_text(
                        '#include "plc.hpp"\n\nvoid scan() {\n'
                        f'    plc::write_output_bits_i16({first}, {count}, 0);\n'
                        '}\n'
                    )
                    with self.assertRaises(CompileError) as raised:
                        compile_source(source, tm3dq16t=expansion)
                    message = str(raised.exception)
                    self.assertIn("packed.cpp:4:5:", message)
                    for detail in details:
                        self.assertIn(detail, message)

    def test_complete_cli_flow_uses_both_banks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, output, trace = root / "show.cpp", root / "out", root / "trace.json"
            source.write_text(
                '#include "plc.hpp"\nvoid scan(){\n'
                + "".join(f"plc::output({i},plc::input({i % 24}));\n" for i in range(32))
                + 'if(plc::input(1)){plc::output(31,!plc::output_state(31));}\n'
                + 'if(plc::input(2)){plc::write_bit("%Q1.0",plc::read_bit("%Q1.15"));}\n'
                + '}\n'
            )
            frames = [{"inputs": {str(i): True}} for i in range(24)]
            frames += [{"inputs": {"2": True, "7": True}}, {"inputs": {}}]
            trace.write_text(json.dumps(frames))
            rc, report, error = cli("compile", source, "--template", EXPANSION, "-o", output)
            self.assertEqual(rc, 0, error)
            self.assertEqual(json.loads(report)["hardware"], {
                "expansion_slot_1": "TM3DQ16T", "digital_outputs": 32,
            })
            generated = output / "program.smbp"
            self.assertEqual(
                ET.tostring(ET.parse(EXPANSION).find(HARDWARE)).split(),
                ET.tostring(ET.parse(generated).find(HARDWARE)).split(),
            )
            recovered = root / "recovered.cpp"
            self.assertEqual(cli("decompile", generated, "-o", recovered)[0], 0)
            self.assertEqual(cli("compile", recovered, "--template",
                                 str(recovered) + ".configuration.smbp", "-o", root / "again")[0], 0)
            rc, _, error = cli("check", source, "--template", EXPANSION, "--trace", trace)
            self.assertEqual(rc, 0, error)
            expected = []
            for frame in frames:
                active = frame["inputs"]
                outputs = [str(i % 24) in active for i in range(32)]
                if "1" in active:
                    outputs[31] = not outputs[31]
                if "2" in active:
                    outputs[16] = outputs[31]
                expected.append(outputs)
            for file in (generated, output / "program.m200.json", root / "again/program.smbp"):
                rc, stdout, error = cli("simulate", file, "--trace", trace)
                self.assertEqual(rc, 0, error)
                self.assertEqual(json.loads(stdout), expected)
            il = (output / "program.il").read_text()
            self.assertIn("ST %Q0.15", il)
            self.assertIn("ST %Q1.0", il)
            self.assertIn("ST %Q1.15", il)

    def test_conditional_write_keeps_the_other_bank_and_uses_first_scan_reset(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, out = root / "conditional.cpp", root / "out"
            source.write_text(
                '#include "plc.hpp"\n'
                'void scan(){if(plc::input(0)){plc::output(8,true);plc::output(16,true);} '
                'if(plc::input(1)){plc::reset_bit("%Q1.0",true);}}\n'
            )
            rc, _, error = cli("compile", source, "--template", EXPANSION, "-o", out)
            self.assertEqual(rc, 0, error)
            il = (out / "program.il").read_text()
            self.assertIn("LD %S13\nR %Q1.0", il)
            vm = Machine(load_project(out / "program.smbp"))
            self.assertEqual(vm.step({0: True})[8:17], [True] + [False] * 7 + [True])
            self.assertEqual(vm.step({})[8:17], [True] + [False] * 7 + [True])
            self.assertEqual(vm.step({1: True})[8:17], [True] + [False] * 8)

    def test_reset_elision_does_not_expand_full_bank_packed_reset(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for bank in (0, 1):
                with self.subTest(bank=bank):
                    base = 16 * bank
                    source = root / f"packed-bank-{bank}.cpp"
                    source.write_text(f'''#include <plc.hpp>
void scan(){{
    if (plc::input(1)) plc::write_output_bits_i16({base},16,-1);
    if (plc::input(1)) plc::output({base},true);
    if (!plc::input(1)) plc::output({base},false);
}}
''')
                    baseline = compile_source(source, tm3dq16t=True, optimize=False)
                    program = compile_source(source, tm3dq16t=True)
                    exported = write_project(program, EXPANSION, source.with_suffix(".smbp"))
                    packed = [["LD %S13", f"[%Q{bank}.0:16:=0]"]]
                    self.assertEqual([rung for rung in baseline.rungs if rung[0] == "LD %S13"], packed)

                    other = 16 * (1 - bank)
                    neighbor = [index % 2 == 0 for index in range(16)]
                    for candidate in (baseline, program, exported):
                        self.assertEqual([rung for rung in candidate.rungs if rung[0] == "LD %S13"], packed)
                        self.assertLessEqual(sum(map(len, candidate.rungs)), sum(map(len, baseline.rungs)))
                        machine = Machine(candidate)
                        machine.outputs[base:base + 16] = [True] * 16
                        machine.outputs[other:other + 16] = neighbor
                        for event, enabled, expected in (
                            (None, False, False), (None, True, True),
                            ("stop", False, True), ("run", False, False),
                            (None, True, True),
                        ):
                            image = machine.step({1: enabled}, timer_event=event)
                            self.assertEqual(image[base:base + 16], [expected] * 16)
                            self.assertEqual(image[other:other + 16], neighbor)

    def test_initial_run_reset_elision_preserves_packed_expansion_reset(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "conditional_packed_reset.cpp"
            source.write_text(
                '#include <plc.hpp>\n'
                'void scan() {\n'
                '    plc::output(16, plc::input(0));\n'
                '    if (plc::input(1)) plc::write_output_bits_i16(16, 16, 0);\n'
                '}\n'
            )
            for optimize in (False, True):
                with self.subTest(optimize=optimize):
                    program = compile_source(source, tm3dq16t=True, optimize=optimize)
                    record = program.metadata["initial_output_reset_elision_translation_validation"]
                    self.assertEqual(record["proved"], 1)
                    self.assertEqual(record["cost_rejection"], {"retained_rungs": 1, "candidate_rungs": 15})
                    native = write_project(program, EXPANSION, source.with_name(f"o{int(optimize)}.smbp"))
                    for candidate in (program, native):
                        self.assertEqual(
                            [rung for rung in candidate.rungs if rung[0] == "LD %S13"],
                            [["LD %S13", "[%Q1.0:16:=0]"]],
                        )
                        for enable, clear, expected_mask in (
                            (False, False, 0x00008000),
                            (True, False, 0x00018000),
                            (False, True, 0x00008000),
                            (True, True, 0x00008000),
                        ):
                            machine = Machine(candidate)
                            machine.step({}, dt_ms=0)
                            machine.outputs[15:] = [True] * 17
                            stopped = machine.step({}, dt_ms=0, timer_event="stop")
                            self.assertEqual(stopped[15:], [True] * 17)
                            image = machine.step({0: enable, 1: clear}, dt_ms=0, timer_event="run")
                            mask = sum(1 << index for index, value in enumerate(image) if value)
                            self.assertEqual(mask, expected_mask, (enable, clear))

    def test_full_expansion_bank_run_reset_is_one_packed_operation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, out = root / "restart.cpp", root / "out"
            source.write_text(
                '#include <plc.hpp>\n'
                'void scan(){if(plc::input(0)) plc::write_output_bits_i16(16,16,-1);}\n'
            )
            rc, _, error = cli("compile", source, "--template", EXPANSION, "-o", out)
            self.assertEqual(rc, 0, error)
            report = json.loads((out / "report.json").read_text())
            self.assertEqual(report["metadata"]["output_reset_translation_validation"], {"proved": 1})
            project = out / "program.smbp"
            program = load_project(project)
            self.assertEqual(
                [rung for rung in program.rungs if rung[0] == "LD %S13"],
                [["LD %S13", "[%Q1.0:16:=0]"]],
            )
            legacy = deepcopy(program)
            resets = [["LD %S13", f"R %Q1.{channel}"] for channel in range(16)]
            legacy.rungs[:1] = resets
            vm, scalar = Machine(program), Machine(legacy)
            for machine in (vm, scalar):
                machine.outputs[:16] = [True] * 16
            for inputs, event, expected in (
                ({0: True}, None, [True] * 32),
                ({}, "stop", [True] * 32),
                ({}, "run", [True] * 16 + [False] * 16),
            ):
                for machine in (vm, scalar):
                    self.assertEqual(machine.step(inputs, 10, event), expected)
            self.assertEqual(scalar.last_scan_instructions - vm.last_scan_instructions, 30)
            self.assertEqual(
                ET.tostring(ET.parse(EXPANSION).find(HARDWARE)).split(),
                ET.tostring(ET.parse(project).find(HARDWARE)).split(),
            )

    def test_uncertain_packed_startup_proof_retains_scalar_resets(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "restart.cpp"
            source.write_text(
                '#include <plc.hpp>\n'
                'void scan(){if(plc::input(0)) plc::write_output_bits_i16(16,16,-1);}\n'
            )
            with patch("m200.io_lowering.prove_series", create=True,
                       return_value=Proof("inconclusive", "test proof limit")):
                program = compile_source(source, tm3dq16t=True)
            checks = program.metadata["output_reset_translation_validation"]
            self.assertEqual(checks, {"inconclusive": 1, "first_inconclusive": "test proof limit"})
            self.assertEqual(
                [rung for rung in program.rungs if rung[0] == "LD %S13"],
                [["LD %S13", f"R %Q1.{channel}"] for channel in range(16)],
            )
            exported = write_project(program, EXPANSION, Path(temp) / "scalar.smbp")
            machine = Machine(exported)
            machine.outputs[:] = [True] * 32
            self.assertEqual(machine.step(), [True] * 16 + [False] * 16)

    def test_partial_expansion_reset_preserves_undeclared_channels(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "restart.cpp"
            source.write_text(
                '#include <plc.hpp>\nvoid scan(){if(plc::input(0)){'
                'plc::output(16,true);plc::output(31,true);}}\n'
            )
            program = compile_source(source, tm3dq16t=True)
            self.assertEqual(program.rungs[:2], [["LD %S13", "R %Q1.0"], ["LD %S13", "R %Q1.15"]])
            machine = Machine(program)
            machine.outputs[:] = [True] * 32
            self.assertEqual(machine.step(), [i not in {16, 31} for i in range(32)])

    def test_undeclared_or_out_of_range_outputs_fail_without_artifacts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, output = root / "bad.cpp", root / "out"
            for body, template in (
                ("plc::output(16,true);", NATIVE),
                ('plc::write_bit("%Q1.0",true);', NATIVE),
                ("plc::output(32,true);", EXPANSION),
                ('plc::write_bit("%Q1.16",true);', EXPANSION),
                ('plc::write_bit("%Q2.0",true);', EXPANSION),
            ):
                with self.subTest(body=body, template=template.name):
                    source.write_text('#include "plc.hpp"\nvoid scan(){' + body + '}\n')
                    self.assertEqual(cli("compile", source, "--template", template, "-o", output)[0], 1)
                    self.assertFalse(output.exists())
        with self.assertRaises(CompileError):
            Machine(Program([["LD 1", "ST %Q1.0"]]))

    def test_default_profile_rejects_expansion_access_and_keeps_prior_native_build(self):
        cases = (
            ("plc::output(16,true);", None, 5, "outside 0..15"),
            ("plc::output(0,plc::output_state(31));", None, 19, "outside 0..15"),
            ('plc::output(0,plc::read_bit("%Q1.0"));', NATIVE, 19, "TM3DQ16T expansion is required for %Q1.0"),
            ("plc::write_output_bits_i16(16,16,0);", NATIVE, 5, "requires TM3DQ16T"),
            ("plc::output(32,true);", EXPANSION, 5, "outside 0..31"),
            ('plc::output(0,plc::read_bit("%Q1.16"));', EXPANSION, 19, "address outside target range: %Q1.16"),
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, destination = root / "profile.cpp", root / "build"
            source.write_text('#include <plc.hpp>\nvoid scan(){plc::output(15,true);}\n')
            status, _, error = cli("compile", source, "--template", NATIVE, "-o", destination)
            self.assertEqual(status, 0, error)
            original_project = load_project(destination / "program.smbp")
            self.assertFalse(original_project.tm3dq16t)
            self.assertEqual(Machine(original_project).step(), [False] * 15 + [True])
            prior = {path.name: path.read_bytes() for path in destination.iterdir() if path.is_file()}
            for statement, template, column, diagnostic in cases:
                with self.subTest(statement=statement, template=template):
                    source.write_text('#include <plc.hpp>\nvoid scan(){\n    '+statement+'\n}\n')
                    options = () if template is None else ("--template", template)
                    status, _, error = cli("compile", source, "-o", destination, *options)
                    self.assertEqual(status, 1, error)
                    self.assertIn(diagnostic, error)
                    self.assertIn(f"profile.cpp:3:{column}:", error)
                    self.assertEqual({path.name for path in destination.iterdir()}, prior.keys())
                    self.assertEqual(
                        {path.name: path.read_bytes() for path in destination.iterdir() if path.is_file()}, prior,
                    )

    def test_raw_il_rejects_noncanonical_addresses_in_both_output_banks(self):
        for address in ("%Q0.00", "%Q0.015", "%Q1.00", "%Q1.015"):
            for rung in (["LD " + address, "ST %Q0.0"], ["LD 1", "ST " + address]):
                with self.subTest(rung=rung), self.assertRaises(CompileError):
                    Machine(Program([rung], tm3dq16t=True))
        admitted = Program([
            ["LD 1", "ST %Q1.15"], ["LD %Q1.15", "ST %Q0.0"],
        ], tm3dq16t=True)
        self.assertEqual(Machine(admitted).step(), [True] + [False] * 30 + [True])

    def test_mismatched_template_rejected(self):
        program = load_project(EXPANSION)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "mismatched.smbp"
            with self.assertRaisesRegex(CompileError, "hardware profile"):
                write_project(program, NATIVE, path)
            self.assertFalse(path.exists())

    def test_unknown_module_profile_fails_closed(self):
        for field, value in (("Reference", "TM3DQ16U/G"), ("Index", "1"),
                             ("IsOptionnal", "true"), ("HardwareId", "0"),
                             ("DIOFunctionalMode", "DIOFunctionalMode2")):
            with tempfile.TemporaryDirectory() as temp, self.subTest(field=field):
                tree = ET.parse(EXPANSION)
                tree.find(".//ModuleExtensionObject/" + field).text = value
                path = Path(temp) / "invalid.smbp"
                tree.write(path, encoding="utf-8")
                with self.assertRaises(CompileError):
                    load_project(path)

    def test_incomplete_bank_and_unknown_output_configuration_fail_closed(self):
        for field in ("missing", "alias", "duplicate", "fallback", "noncanonical"):
            with tempfile.TemporaryDirectory() as temp, self.subTest(field=field):
                tree = ET.parse(EXPANSION)
                outputs = tree.find(".//ModuleExtensionObject/DigitalOutputs")
                if field == "missing":
                    outputs.remove(outputs[-1])
                elif field == "alias":
                    outputs[0].find("Address").text = "%Q0.0"
                elif field == "duplicate":
                    outputs[-1].find("Index").text = "0"
                    outputs[-1].find("Address").text = "%Q1.0"
                elif field == "noncanonical":
                    outputs[10].find("Index").text = "1_0"
                else:
                    ET.SubElement(outputs[-1], "FallbackValue").text = "1"
                path = Path(temp) / "invalid.smbp"
                tree.write(path, encoding="utf-8")
                with self.assertRaises(CompileError):
                    load_project(path)

    def test_expansion_requires_coherent_cpu_identity_and_complete_native_bank(self):
        last_output = "DigitalOutputs/DiscretOutput[Address='%Q0.15']"
        cases = (
            ("Index", "1", "CPU Index 0"),
            ("IsExpander", "true", "CPU IsExpander false"),
            ("HardwareId", "129", "CPU HardwareId 1970"),
            ("TechnicalConfiguration/NumRelays", "16", "CPU NumRelays 0"),
            ("TechnicalConfiguration/NumTransistors", "8", "CPU NumTransistors 16"),
            (last_output, None, "all 16 native outputs"),
            ("DigitalOutputs", None, "all 16 native outputs"),
            (last_output + "/Index", "015", "invalid or duplicate I/O descriptor"),
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, destination = root / "both.cpp", root / "build"
            source.write_text('#include <plc.hpp>\n'
                              'void scan(){plc::output(15,true);plc::output(31,true);}\n')
            status, _, error = cli("compile", source, "--template", EXPANSION, "-o", destination)
            self.assertEqual(status, 0, error)
            original = destination.resolve()
            prior = {path.name: path.read_bytes() for path in destination.iterdir()}
            path = root / "invalid.smbp"
            for field, replacement, diagnostic in cases:
                with self.subTest(field=field):
                    tree = ET.parse(EXPANSION)
                    cpu = tree.find("HardwareConfiguration/Plc/Cpu")
                    parent_path, _, name = field.rpartition("/")
                    parent = cpu.find(parent_path) if parent_path else cpu
                    node = parent.find(name)
                    if replacement is None:
                        parent.remove(node)
                    else:
                        node.text = replacement
                    tree.write(path, encoding="utf-8")

                    for command in (("validate", source, "--template", path),
                                    ("compile", source, "--template", path, "-o", destination)):
                        with patch("m200.cli.compile_source") as source_compiler:
                            status, _, error = cli(*command)
                        source_compiler.assert_not_called()
                        self.assertEqual(status, 1, error)
                        self.assertIn(diagnostic, error)
                    with self.assertRaisesRegex(CompileError, diagnostic):
                        load_project(path)
                    self.assertEqual(destination.resolve(), original)
                    self.assertEqual({item.name: item.read_bytes() for item in destination.iterdir()}, prior)

    def test_expansion_requires_complete_canonical_cpu_input_bank_before_publishing(self):
        output = FIXTURES.parent.parent / "output"
        output.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="tm3-input-profile-", dir=output) as temp:
            root = Path(temp)
            source, destination = root / "two-banks.cpp", root / "build"
            source.write_text(
                "#include <plc.hpp>\n"
                "void scan(){plc::output(15,plc::input(0));plc::output(31,plc::input(23));}\n"
            )
            status, _, error = cli("compile", source, "--template", EXPANSION, "-o", destination)
            self.assertEqual(status, 0, error)
            program = load_project(destination / "program.smbp")
            machine = Machine(program)
            for inputs, expected in (
                ({"0": True}, 1 << 15), ({"23": True}, 1 << 31), ({}, 0),
            ):
                actual = machine.step(inputs)
                self.assertEqual(sum(bit << index for index, bit in enumerate(actual)), expected)
            original = destination.resolve()
            prior = {path.name: path.read_bytes() for path in destination.iterdir()}
            cases = (
                ("last-input-missing", "all 24 native inputs"),
                ("input-bank-missing", "all 24 native inputs"),
                ("noncanonical-index", "invalid or duplicate I/O descriptor"),
            )
            for case, diagnostic in cases:
                with self.subTest(case=case):
                    tree = ET.parse(EXPANSION)
                    cpu = tree.find("HardwareConfiguration/Plc/Cpu")
                    bank = cpu.find("DigitalInputs")
                    last = bank.find("DiscretInput[Address='%I0.23']")
                    if case == "last-input-missing":
                        bank.remove(last)
                    elif case == "input-bank-missing":
                        cpu.remove(bank)
                    else:
                        last.find("Index").text = "2_3"
                    template = root / (case + ".smbp")
                    tree.write(template, encoding="utf-8")
                    for command in (
                        ("validate", source, "--template", template),
                        ("compile", source, "--template", template, "-o", destination),
                    ):
                        status, _, error = cli(*command)
                        self.assertEqual(status, 1, error)
                        self.assertIn(diagnostic, error)
                    with self.assertRaisesRegex(CompileError, diagnostic):
                        load_project(template)
                    self.assertEqual(destination.resolve(), original)
                    self.assertEqual({path.name: path.read_bytes() for path in destination.iterdir()}, prior)

    def test_technical_capability_metadata_matches_the_observed_profile(self):
        for change in ("missing", "unobserved_cpu_tag", "unobserved_pto_tag"):
            with tempfile.TemporaryDirectory() as temp, self.subTest(change=change):
                tree = ET.parse(EXPANSION)
                technical = tree.find(".//ModuleExtensionObject/TechnicalConfiguration")
                if change == "missing":
                    technical.remove(technical.find("NumRelays"))
                elif change == "unobserved_cpu_tag":
                    ET.SubElement(technical, "RtcMax").text = "0"
                else:
                    ET.SubElement(technical.find("PtoConfiguration"), "UnexpectedMax").text = "0"
                path = Path(temp) / "invalid.smbp"
                tree.write(path, encoding="utf-8")
                with self.assertRaises(CompileError):
                    load_project(path)
