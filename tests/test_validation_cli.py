import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from m200.cli import main
from m200.il import Machine
from m200.ladder_lowering import lower_proved_word_sign_contacts
from m200.model import CompileError, Program
from m200.project import load_project, write_project


TEMPLATE = Path(__file__).parent / "fixtures/official_tm200ce40t_memory.smbp"
MODBUS_TEMPLATE = TEMPLATE.with_name("official_tm200ce40t_modbus_bare_abort_read.smbp")
MODBUS_SOURCE = (
    TEMPLATE.parents[2] / "examples/compiler_reliability/modbus_replay/poller.cpp"
)


class ValidationCLITests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "case.cpp"

    def run_cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = main([str(arg) for arg in args])
        return status, stdout.getvalue(), stderr.getvalue()

    def validate(self, source, *options):
        self.source.write_text(source, encoding="utf-8")
        return self.run_cli("validate", self.source, *options)

    def test_indexed_packed_dword_error_points_to_the_source_before_staging(self):
        source = """#include <plc.hpp>
plc::WordMemory common{32};
void scan() {
    plc::write_word(10, plc::read_word_indexed(1, 2));
    plc::write_dword(20, plc::read_input_bits_i32(0, 24));
}
"""
        status, stdout, stderr = self.validate(source, "--template", TEMPLATE)
        self.assertEqual(status, 1)
        self.assertEqual(stderr, "")
        result = json.loads(stdout)
        self.assertEqual(result["status"], "native_errors_rejected")
        self.assertEqual(result["checks"]["smbp"], "skipped_due_to_native_errors")
        error = result["diagnostics"][0]
        self.assertEqual(error["code"], "native_packed_dword_indexed_memory")
        self.assertRegex(error["resource"], r"^%MD[0-9]+$")
        self.assertEqual(error["locations"][0]["line"], 5)
        output = self.root / "indexed-build"
        with patch("m200.cli.stage_build") as stage:
            status, _, stderr = self.run_cli(
                "compile", self.source, "--template", TEMPLATE, "-o", output,
            )
        self.assertEqual(status, 1)
        self.assertIn(f"{self.source.name}:5:", stderr)
        stage.assert_not_called()
        self.assertFalse(output.exists())

    def test_closed_report_pipe_indicates_the_build_was_already_activated(self):
        self.source.write_text("#include <plc.hpp>\nvoid scan(){ plc::output(0, true); }\n")
        output = self.root / "closed-pipe"
        reader, writer = os.pipe()
        os.close(reader)
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "m200", "compile", str(self.source), "-o", str(output)],
                stdout=writer, stderr=subprocess.PIPE, text=True, timeout=15,
            )
        finally:
            os.close(writer)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn(f"Build is active at {output}", proc.stderr)
        self.assertIn("output pipe closed", proc.stderr)
        first = output.resolve()
        self.assertTrue((first / "report.json").is_file())
        status, stdout, stderr = self.run_cli("compile", self.source, "-o", output)
        self.assertEqual(status, 0, stderr)
        self.assertTrue(json.loads(stdout)["artifacts"])
        self.assertNotEqual(output.resolve(), first)

    def test_native_build_reports_a_signed_word_comparison_with_zero(self):
        source = """#include <plc.hpp>
void scan() {
    plc::output(0, plc::read_word(20) < 0);
}
"""
        status, stdout, stderr = self.validate(source)
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["diagnostics"], [])
        legacy = self.root / "legacy.smbp"
        project = ET.parse(TEMPLATE)
        project.find("ManagementLevel").text = "FunctLevelMan7_0"
        project.write(legacy, encoding="utf-8")
        status, stdout, stderr = self.validate(source, "--template", legacy)
        self.assertEqual(status, 0, stderr)
        warning, = json.loads(stdout)["diagnostics"]
        self.assertEqual((warning["code"], warning["resource"], warning["certainty"]),
                         ("native_word_sign_comparison", "%MW20", "potential"))
        self.assertEqual([entry["line"] for entry in warning["locations"]], [3])
        output = self.root / "native-build"
        status, stdout, stderr = self.run_cli("compile", self.source, "--template", legacy, "-o", output)
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["native_compatibility_diagnostics"], [warning])
        previous = output.resolve()
        files = {path.name: path.read_bytes() for path in previous.iterdir()}
        status, _, stderr = self.run_cli("compile", self.source, "--template", legacy, "-o", output, "--strict")
        self.assertEqual(status, 1)
        self.assertIn("negative WORD", stderr)
        self.assertEqual(output.resolve(), previous)
        self.assertEqual({path.name: path.read_bytes() for path in previous.iterdir()}, files)

    def test_native_build_uses_the_sign_bit_after_a_proved_full_word_definition(self):
        source = """#include <plc.hpp>
void scan() {
    plc::write_word(20, 12);
    if (plc::input(0)) plc::write_word(20, -32768);
    plc::output(1, plc::read_word(20) < 0);
}
"""
        status, stdout, stderr = self.validate(source, "--template", TEMPLATE, "--strict")
        self.assertEqual(status, 0, stderr or stdout)
        self.assertEqual(json.loads(stdout)["diagnostics"], [])
        output = self.root / "qualified-build"
        status, stdout, stderr = self.run_cli(
            "compile", self.source, "--template", TEMPLATE, "-o", output, "--strict"
        )
        self.assertEqual(status, 0, stderr)
        proof = json.loads(stdout)["metadata"]["native_word_sign_translation_validation"]
        self.assertEqual(proof, {"proved": 1})
        text = (output / "program.smbp").read_text()
        self.assertIn("<Descriptor>%MW20:X15</Descriptor>", text)
        self.assertNotIn("%MW20&lt;0", text)
        self.assertIn("LD %MW20:X15", (output / "program.il").read_text())
        mapping = json.loads((output / "source-map.json").read_text())
        self.assertTrue(any(location.get("line") == 5
                            for row in mapping["smbp"]["master"]["rungs"] for location in row["origins"]))
        trace = self.root / "trace.json"
        trace.write_text(json.dumps([{"inputs": {"0": False}}, {"inputs": {"0": True}},
                                     {"inputs": {"0": False}}]))
        expected = self.root / "expected.json"
        expected.write_text(json.dumps([{"mask": 0}, {"mask": 2}, {"mask": 0}]))
        status, stdout, stderr = self.run_cli(
            "check", self.source, "--template", TEMPLATE, "--trace", trace, "--expect", expected,
            "--compare-unoptimized", "--compare-unshared",
        )
        self.assertEqual(status, 0, stderr)
        self.assertTrue(json.loads(stdout)["generated_smbp_vs_il"])

    def test_native_sign_rewrite_preserves_proof_results_for_mixed_sites(self):
        source = """#include <plc.hpp>
void scan() {
    plc::write_word(20, -1);
    plc::output(0, plc::read_word(20) < 0);
    plc::output(1, plc::read_word(21) < 0);
}
"""
        self.source.write_text(source)
        output = self.root / "mixed-build"
        status, stdout, stderr = self.run_cli("compile", self.source, "--template", TEMPLATE, "-o", output)
        self.assertEqual(status, 0, stderr)
        result = json.loads(stdout)
        proof = result["metadata"]["native_word_sign_translation_validation"]
        self.assertEqual((proof["proved"], proof["disproved"]), (1, 1))
        self.assertEqual(result["metadata"]["native_word_sign_full_read_translation_validation"], {"proved": 1})
        self.assertNotIn("native_compatibility_diagnostics", result)

    def test_native_minus_one_form_uses_the_full_read_if_the_word_can_be_indeterminate(self):
        known = """#include <plc.hpp>
void scan() {
    plc::write_word(20, 0);
    plc::output(0, plc::read_word(20) <= -1);
}
"""
        status, _, stderr = self.validate(known, "--template", TEMPLATE, "--strict")
        self.assertEqual(status, 0, stderr)
        output = self.root / "known-sign"
        status, stdout, stderr = self.run_cli(
            "compile", self.source, "--template", TEMPLATE, "-o", output, "--strict",
        )
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["metadata"]["native_word_sign_translation_validation"],
                         {"proved": 1})
        self.assertIn("<Descriptor>%MW20:X15</Descriptor>", (output / "program.smbp").read_text())

        unknown = known.replace("    plc::write_word(20, 0);\n", "")
        status, stdout, stderr = self.validate(unknown, "--template", TEMPLATE, "--strict")
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["diagnostics"], [])
        status, stdout, stderr = self.run_cli(
            "compile", self.source, "--template", TEMPLATE, "-o", output, "--strict",
        )
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["metadata"]["native_word_sign_full_read_translation_validation"],
                         {"proved": 1})
        self.assertIn(["LD [%MW20=%MW20]", "AND %MW20:X15", "ST %Q0.0"],
                      load_project(output / "program.smbp").rungs)

    def test_native_sign_rewrite_never_assumes_fallthrough_into_a_label(self):
        raw = Program([
            ["LD %I0.0", "JMPC %L1"],
            ["LD 1", "[%MW20:=-1]"],
            ["%L1:", "LD [%MW20<0]", "ST %Q0.0"],
        ])
        output = self.root / "bypass.smbp"
        write_project(raw, TEMPLATE, output)
        emitted = load_project(output)
        self.assertIn(["%L1:", "LD [%MW20=%MW20]", "AND %MW20:X15", "ST %Q0.0"], emitted.rungs)

    def test_native_sign_series_preserves_first_word_fault_and_short_circuit(self):
        guards = ["LD %I0.0", "AND [%MW20<=-1]", "ST %Q0.0"]
        rungs = [["LD 1", "ST %Q0.1"], guards, ["LD 1", "[%MW21:=123]"]]
        origins = [{}, {"instruction_origins": [{"line": 10}, {"line": 11}, {"line": 12}]}, {}]
        program = Program(rungs, metadata={"rung_origins": origins})
        lowered = lower_proved_word_sign_contacts(program, "FunctLevelMan21_0")
        word_read = ["LD %I0.0", "AND [%MW20=%MW20]", "AND %MW20:X15", "ST %Q0.0"]
        self.assertEqual(lowered.rungs, [rungs[0], word_read, rungs[2]])
        self.assertEqual(lowered.metadata["rung_origins"][1]["instruction_origins"],
                         [{"line": 10}, {"line": 11}, {"line": 11}, {"line": 12}])
        self.assertEqual(program.metadata["rung_origins"][1]["instruction_origins"],
                         [{"line": 10}, {"line": 11}, {"line": 12}])

        output = self.root / "sign-series.smbp"
        exported = write_project(program, TEMPLATE, output)
        self.assertIn(word_read, exported.rungs)
        for candidate in (program, lowered, exported):
            with self.subTest(rungs=candidate.rungs):
                machine = Machine(candidate)
                machine.indeterminate.words[20] = (1, "first word fault")
                machine.step({0: False})
                self.assertEqual(machine.outputs[:2], [False, True])
                self.assertEqual(machine.words[21], 123)
                machine.words[21] = 0
                with self.assertRaisesRegex(CompileError, "first word fault"):
                    machine.step({0: True})
                self.assertEqual(machine.outputs[:2], [False, True])
                self.assertEqual(machine.words[21], 0)

    def test_native_sign_series_keeps_an_already_full_ladder_rung(self):
        instructions = ["LD %I0.0", *[f"AND %I0.{index}" for index in range(1, 8)],
                        "AND [%MW20<0]", "ST %Q0.0"]
        raw = Program([instructions])
        output = self.root / "full-rung.smbp"
        emitted = write_project(raw, TEMPLATE, output)
        self.assertEqual(emitted.rungs, [instructions])

    def test_native_export_accepts_a_missing_source_origin_table(self):
        raw = Program([["LD [%MW20<0]", "ST %Q0.0"]], metadata={"rung_origins": None})
        expected = [["LD [%MW20=%MW20]", "AND %MW20:X15", "ST %Q0.0"]]
        emitted = write_project(raw, TEMPLATE, self.root / "origins-absent.smbp")
        self.assertEqual(emitted.rungs, expected)
        self.assertIsNone(raw.metadata["rung_origins"])

    def test_native_parallel_coils_share_a_profitable_guard_and_keep_both_source_lines(self):
        self.source.write_text("""#include <plc.hpp>
void scan() {
    plc::output(0, plc::input(0) && plc::input(1) && plc::input(2));
    plc::output(1, plc::input(0) && plc::input(1) && plc::input(2));
}
""")
        output = self.root / "two-coils"
        status, stdout, stderr = self.run_cli(
            "compile", self.source, "--template", TEMPLATE, "-o", output, "--strict"
        )
        self.assertEqual(status, 0, stderr)
        report = json.loads(stdout)
        self.assertEqual(report["metadata"]["native_parallel_coil_translation_validation"],
                         {"proved": 1})
        self.assertEqual(report["generated_project_resources"]["rungs"], 1)
        self.assertEqual(report["generated_project_resources"]["il_instructions"], 7)
        project = load_project(output / "program.smbp")
        self.assertEqual(project.rungs, [["LD %I0.0", "AND %I0.1", "AND %I0.2",
                                          "MPS", "ST %Q0.0", "MPP", "ST %Q0.1"]])
        mapping = json.loads((output / "source-map.json").read_text())
        exported, = mapping["smbp"]["master"]["rungs"]
        self.assertEqual(sorted({origin["line"] for origin in exported["origins"]}), [3, 4])
        trace, expected = self.root / "two-coils-trace.json", self.root / "two-coils-expected.json"
        trace.write_text(json.dumps([
            {"inputs": {str(bit): bool(mask & (1 << bit)) for bit in range(3)}} for mask in range(8)
        ]))
        expected.write_text(json.dumps([{"mask": 0}] * 7 + [{"mask": 3}]))
        status, stdout, stderr = self.run_cli(
            "check", self.source, "--template", TEMPLATE, "--trace", trace, "--expect", expected,
            "--compare-unoptimized", "--compare-unshared",
        )
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["frames"], 8)

    def test_native_parallel_coils_keep_the_aliasing_and_unprofitable_forms(self):
        aliasing = [
            ["LD %M20", "AND %I0.1", "AND %I0.2", "R %M20"],
            ["LD %M20", "AND %I0.1", "AND %I0.2", "S %M22"],
        ]
        short = [["LD %M3", "R %M0"], ["LD %M3", "S %M2"]]
        for name, rungs in (("aliasing", aliasing), ("short", short)):
            with self.subTest(name=name):
                result = write_project(Program(rungs), TEMPLATE, self.root / f"{name}.smbp")
                self.assertEqual(result.rungs, rungs)

    def test_native_sign_rewrite_keeps_the_read_with_a_missing_definition(self):
        source = """#include <plc.hpp>
void scan() {
    if (plc::input(0)) plc::write_word(20, -1);
    plc::output(1, plc::read_word(20) < 0);
}
"""
        status, stdout, stderr = self.validate(source, "--template", TEMPLATE)
        self.assertEqual(status, 0, stderr)
        output = self.root / "unqualified-build"
        status, stdout, stderr = self.run_cli("compile", self.source, "--template", TEMPLATE, "-o", output)
        self.assertEqual(status, 0, stderr)
        record, = json.loads(stdout)["metadata"]["native_word_sign_translation_validation"]["counterexamples"]
        self.assertEqual(record["reason"], "first read fault changes")
        self.assertIn(["LD [%MW20=%MW20]", "AND %MW20:X15", "ST %Q0.1"],
                      load_project(output / "program.smbp").rungs)
        status, stdout, stderr = self.run_cli(
            "replay-proof", output / "report.json", "--family", "native_word_sign_translation_validation"
        )
        self.assertEqual(status, 0, stderr)
        result = json.loads(stdout)
        self.assertEqual(result["observations"]["original"]["fault"], "%MW20")
        self.assertIsNone(result["observations"]["candidate"]["fault"])

    def test_native_sign_warning_reports_reached_subroutine_location(self):
        source = """#include <plc.hpp>
void leaf() { plc::output(0, plc::read_word(20) < 0); }
plc::Subroutine sr{0, leaf, "sign", 2};
void scan() { sr.call(plc::input(0)); }
"""
        status, stdout, stderr = self.validate(source, "--template", TEMPLATE)
        self.assertEqual(status, 0, stderr)
        result = json.loads(stdout)
        self.assertEqual(result["coverage"]["status"], "complete")
        warning, = result["diagnostics"]
        self.assertEqual((warning["code"], warning["certainty"]),
                         ("native_word_sign_comparison", "potential"))
        location, = warning["locations"]
        self.assertEqual((location["subroutine"], location["line"]), (0, 2))
        self.assertIn("can evaluate a negative value", warning["message"])

    def test_checks_project_admission_without_creating_build_files(self):
        status, stdout, stderr = self.validate(
            '#include <plc.hpp>\nvoid scan(){plc::output(0,plc::input(0));}\n',
            "--template", TEMPLATE,
        )
        self.assertEqual(status, 0, stderr)
        result = json.loads(stdout)
        self.assertEqual(result["checks"]["smbp"], "passed")
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(set(self.root.iterdir()), {self.source})

    def test_rejects_static_errors_before_leaving_artifacts(self):
        for body, expected in (
            ("void scan( { }", "Clang rejected C++"),
            ("void scan(){bool uninitialized;plc::output(0,uninitialized);}", "bool variables must have an initializer"),
            ("plc::Ton a{0,100,1};plc::Ton b{0,100,2};void scan(){}", "duplicate native timer index"),
        ):
            with self.subTest(body=body):
                status, stdout, stderr = self.validate('#include <plc.hpp>\n' + body, "--template", TEMPLATE)
                self.assertEqual(status, 1)
                self.assertEqual(stdout, "")
                self.assertIn(expected, stderr)
                self.assertEqual(set(self.root.iterdir()), {self.source})

    def test_template_reports_unsupported_export_before_leaving_artifacts(self):
        status, stdout, stderr = self.validate("""#include <plc.hpp>
bool bits[2]={true};
void scan(){
    plc::i16 index=0;
    if(plc::input(0)){index=1;}
    plc::output(0,bits[index]);
}""", "--template", TEMPLATE)
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        self.assertIn("indexed-bit functional-level mapping is unverified for SMBP", stderr)
        self.assertEqual(set(self.root.iterdir()), {self.source})

    def test_invalid_cpu_behavior_is_rejected_before_build(self):
        self.source.write_text('#include <plc.hpp>\nvoid scan(){plc::output(0,false);}\n')
        template = self.root / "profile.smbp"
        output = self.root / "build"
        for field, value in (
            ("StartingMode", "NotARealStartupMode"),
            ("WatchdogPeriod", "-7"),
            ("WatchdogPeriod", "9"),
            ("WatchdogPeriod", "501"),
            ("AutoSaveRamOnEeprom", "banana"),
        ):
            with self.subTest(field=field, value=value):
                project = ET.parse(TEMPLATE)
                project.find(".//CpuBehavior/" + field).text = value
                project.write(template, encoding="utf-8")
                for command, options in (("validate", ("--strict",)), ("compile", ("-o", output))):
                    status, stdout, stderr = self.run_cli(
                        command, self.source, "--template", template, *options
                    )
                    self.assertEqual(status, 1, stdout or stderr)
                    self.assertIn(field, stderr)
                    self.assertEqual(set(self.root.iterdir()), {self.source, template})

    def test_known_cpu_behavior_modes_and_watchdog_bounds_survive_export(self):
        self.source.write_text('#include <plc.hpp>\nvoid scan(){plc::output(0,false);}\n')
        template = self.root / "profile.smbp"
        for index, (mode, period, save) in enumerate((
            ("StartAsPreviousState", "10", "true"),
            ("StartInStop", "500", "false"),
            ("StartInRun", "250", "true"),
            ("StartAutoRunForced", "250", "false"),
        )):
            with self.subTest(mode=mode, period=period, save=save):
                project = ET.parse(TEMPLATE)
                behavior = project.find(".//CpuBehavior")
                field_values = {"StartingMode": mode, "WatchdogPeriod": period,
                                "AutoSaveRamOnEeprom": save}
                for field, value in field_values.items():
                    behavior.find(field).text = value
                project.write(template, encoding="utf-8")
                out = self.root / f"build-{index}"
                status, _, stderr = self.run_cli("compile", self.source, "--template", template, "-o", out)
                self.assertEqual(status, 0, stderr)
                exported = ET.parse(out / "program.smbp").find(".//CpuBehavior")
                self.assertEqual({field: exported.findtext(field) for field in field_values}, field_values)

    def test_strict_rejects_reported_diagnostics_and_keeps_normal_compilation(self):
        source = """#include <plc.hpp>
void scan() {
    plc::output(0,plc::input(0));
    plc::output(0,plc::input(1));
}
"""
        status, stdout, stderr = self.validate(source, "--template", TEMPLATE)
        self.assertEqual(status, 0, stderr)
        result = json.loads(stdout)
        self.assertTrue(any(note["code"] == "multiple_output_writes" for note in result["diagnostics"]))
        status, stdout, stderr = self.validate(source, "--template", TEMPLATE, "--strict")
        self.assertEqual(status, 1, stderr)
        result = json.loads(stdout)
        self.assertEqual(result["status"], "warnings_rejected")
        self.assertEqual(result["checks"]["smbp"], "skipped_due_to_warnings")
        self.assertEqual(set(self.root.iterdir()), {self.source})
        out = self.root / "build"
        status, stdout, stderr = self.run_cli(
            "compile", self.source, "--template", TEMPLATE, "-o", out, "--strict"
        )
        self.assertEqual(status, 1)
        self.assertFalse(stdout)
        self.assertIn("case.cpp:3:", stderr)
        self.assertIn("case.cpp:4:", stderr)
        self.assertIn("%Q0.0", stderr)
        self.assertIn("CP12", stderr)
        self.assertEqual(set(self.root.iterdir()), {self.source})
        status, _, stderr = self.run_cli("compile", self.source, "--template", TEMPLATE, "-o", self.root / "build")
        self.assertEqual(status, 0, stderr)
        self.assertTrue((self.root / "build/program.smbp").is_file())

    def test_native_wide_arithmetic_flag_dependency_is_reported_and_strict_preserves_build(self):
        source = """#include <plc.hpp>
void scan() {
    plc::clear_arithmetic_error();
    plc::write_dword(20, plc::add_i32(plc::read_dword(24), 1));
    plc::output(0, plc::system(18));
}
"""
        code = "native_simulator_s18_after_dword_arithmetic"
        status, stdout, stderr = self.validate(source, "--template", TEMPLATE)
        self.assertEqual(status, 0, stderr)
        warning, = json.loads(stdout)["diagnostics"]
        self.assertEqual((warning["severity"], warning["code"], warning["resource"]),
                         ("warning", code, "%S18"))
        self.assertEqual([location["line"] for location in warning["locations"]], [4, 5])
        out = self.root / "build"
        status, stdout, stderr = self.run_cli("compile", self.source, "--template", TEMPLATE, "-o", out)
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["native_compatibility_diagnostics"], [warning])
        active = out.resolve(strict=True)
        before = {artifact.name: artifact.read_bytes() for artifact in active.iterdir()}
        for command, args in (("validate", ()), ("compile", ("-o", out))):
            status, stdout, stderr = self.run_cli(command, self.source, "--template", TEMPLATE, "--strict", *args)
            self.assertEqual(status, 1, stdout or stderr)
            if command == "validate":
                self.assertEqual(json.loads(stdout)["status"], "warnings_rejected")
            else:
                self.assertIn("case.cpp:4:", stderr)
                self.assertIn("case.cpp:5:", stderr)
                self.assertIn("simulator", stderr)
            self.assertEqual(out.resolve(strict=True), active)
            self.assertEqual({artifact.name: artifact.read_bytes() for artifact in active.iterdir()}, before)

        # Independent limit check and numerical result retain their own meaning.
        checked = source.replace("    plc::clear_arithmetic_error();\n", "").replace(
            "plc::output(0, plc::system(18));", "plc::output(0, plc::read_dword(24) == 2147483647);")
        status, stdout, stderr = self.validate(checked, "--template", TEMPLATE, "--strict")
        self.assertEqual(status, 0, stderr or stdout)
        self.assertEqual(json.loads(stdout)["diagnostics"], [])

    def test_native_s18_warning_identifies_same_scan_subroutine_dependency(self):
        source = """#include <plc.hpp>
void leaf() { plc::write_dword(20, plc::sub_i32(plc::read_dword(24), 1)); }
plc::Subroutine sr{0, leaf, "arithmetic", 2};
void scan() {
    plc::clear_arithmetic_error();
    sr.call(plc::input(0));
    plc::output(0, plc::system(18));
}
"""
        status, stdout, stderr = self.validate(source, "--template", TEMPLATE)
        self.assertEqual(status, 0, stderr or stdout)
        result = json.loads(stdout)
        self.assertEqual(result["coverage"]["status"], "complete")
        warning, = result["diagnostics"]
        self.assertEqual(warning["code"], "native_simulator_s18_after_dword_arithmetic")
        self.assertEqual([(location["line"], location.get("subroutine")) for location in warning["locations"]],
                         [(2, 0), (7, None)])
        self.assertIn("in the same scan", warning["message"])
        status, stdout, stderr = self.run_cli("compile", self.source, "--template", TEMPLATE, "-o", self.root / "out")
        self.assertEqual(status, 0, stderr or stdout)
        self.assertEqual(json.loads(stdout)["native_compatibility_diagnostics"], [warning])

    def test_strict_validation_rejects_incomplete_analysis(self):
        for strict in (False, True):
            with self.subTest(strict=strict):
                args = ("--strict",) if strict else ()
                status, stdout, stderr = self.run_cli(
                    "validate", MODBUS_SOURCE, "--template", MODBUS_TEMPLATE, *args
                )
                self.assertEqual(status, int(strict), stderr or stdout)
                result = json.loads(stdout)
                self.assertEqual(result["coverage"]["status"], "partial")
                self.assertTrue(any("communication" in limit for limit in result["coverage"]["limits"]))
                self.assertEqual(result["diagnostics"], [])
                self.assertEqual(
                    result["status"], "analysis_incomplete" if strict else "validation_passed"
                )
                self.assertEqual(
                    result["checks"]["smbp"], "skipped_due_to_incomplete_analysis" if strict else "passed"
                )

    def test_strict_compile_preserves_the_active_generation_on_incomplete_analysis(self):
        self.source.write_text('#include <plc.hpp>\nvoid scan(){plc::output(0,false);}\n')
        out = self.root / "build"
        status, _, stderr = self.run_cli("compile", self.source, "--template", TEMPLATE, "-o", out)
        self.assertEqual(status, 0, stderr)
        active = out.resolve(strict=True)
        before = {file.name: file.read_bytes() for file in active.iterdir()}
        status, stdout, stderr = self.run_cli(
            "compile", MODBUS_SOURCE, "--template", MODBUS_TEMPLATE, "-o", out, "--strict"
        )
        self.assertEqual(status, 1)
        self.assertFalse(stdout)
        self.assertIn("PLC analysis incomplete", stderr)
        self.assertIn("communication", stderr)
        self.assertEqual(out.resolve(strict=True), active)
        self.assertEqual({file.name: file.read_bytes() for file in out.iterdir()}, before)

    def test_strict_compile_rejects_literal_division_by_zero_before_publication(self):
        out = self.root / "build"
        self.source.write_text("#include <plc.hpp>\nvoid scan(){plc::write_word(0,1);}\n")
        status, _, stderr = self.run_cli("compile", self.source, "--template", TEMPLATE, "-o", out)
        self.assertEqual(status, 0, stderr)
        active = out.resolve(strict=True)
        status, stdout, stderr = self.validate(
            "#include <plc.hpp>\nvoid scan(){\n    plc::div_word(0,1,0);\n}\n",
            "--template", TEMPLATE, "--strict",
        )
        self.assertEqual(status, 1, stderr or stdout)
        diagnostic, = json.loads(stdout)["diagnostics"]
        self.assertEqual(diagnostic["code"], "integer_zero_divisor")
        self.assertEqual(diagnostic["locations"][0]["line"], 3)
        status, _, stderr = self.run_cli("compile", self.source, "--template", TEMPLATE, "--strict", "-o", out)
        self.assertEqual(status, 1)
        self.assertIn("case.cpp:3:", stderr)
        self.assertIn("literal zero divisor", stderr)
        self.assertEqual(out.resolve(strict=True), active)

    def test_native_compile_rejects_guarded_literal_zero_without_strict(self):
        out = self.root / "build"
        self.source.write_text("#include <plc.hpp>\nvoid scan(){plc::write_word(0,1);}\n")
        status, _, stderr = self.run_cli("compile", self.source, "--template", TEMPLATE, "-o", out)
        self.assertEqual(status, 0, stderr)
        active = out.resolve(strict=True)
        before = {file.name: file.read_bytes() for file in active.iterdir()}
        rejected = """#include <plc.hpp>
void scan() {
    if (plc::input(0)) plc::div_word(0, 1, 0);
}
"""
        status, stdout, stderr = self.validate(rejected, "--template", TEMPLATE)
        self.assertEqual(status, 1, stderr or stdout)
        result = json.loads(stdout)
        self.assertEqual(result["status"], "native_errors_rejected")
        self.assertEqual(result["checks"]["smbp"], "skipped_due_to_native_errors")
        diagnostic, = result["diagnostics"]
        self.assertEqual((diagnostic["severity"], diagnostic["code"]), ("error", "integer_zero_divisor"))
        self.assertEqual(diagnostic["locations"][0]["line"], 3)
        status, stdout, stderr = self.run_cli("compile", self.source, "--template", TEMPLATE, "-o", out)
        self.assertEqual(status, 1, stderr or stdout)
        self.assertIn("case.cpp:3:", stderr)
        self.assertIn("literal zero divisor", stderr)
        self.assertEqual(out.resolve(strict=True), active)
        self.assertEqual({file.name: file.read_bytes() for file in out.iterdir()}, before)
        status, stdout, stderr = self.validate(rejected)
        self.assertEqual(status, 0, stderr or stdout)
        warning, = json.loads(stdout)["diagnostics"]
        self.assertEqual(warning["severity"], "warning")

    def test_native_literal_zero_checks_word_and_dword_remainders_and_subroutines(self):
        source = """#include <plc.hpp>
void leaf() { plc::rem_dword(20, 1, 0); }
plc::Subroutine sr{0, leaf, "arithmetic", 2};
void scan() {
    plc::div_dword(10, 1, 0);
    plc::rem_word(12, 1, 0);
    sr.call(plc::input(0));
}
"""
        status, stdout, stderr = self.validate(source, "--template", TEMPLATE)
        self.assertEqual(status, 1, stderr or stdout)
        result = json.loads(stdout)
        self.assertEqual(result["status"], "native_errors_rejected")
        actual = [
            (d["resource"], d["locations"][0]["line"], d["locations"][0].get("subroutine"))
            for d in result["diagnostics"]
        ]
        self.assertEqual(actual, [("%MD10", 5, None), ("%MW12", 6, None), ("%MD20", 2, 0)])

    def test_native_literal_zero_gate_accepts_nonzero_literals_and_runtime_divisors(self):
        source = """#include <plc.hpp>
void scan() {
    plc::div_word(0, 1, 1);
    plc::rem_dword(2, 10, 3);
    plc::div_word(5, 1, plc::read_word(4));
}
"""
        status, stdout, stderr = self.validate(source, "--template", TEMPLATE)
        self.assertEqual(status, 0, stderr or stdout)
        result = json.loads(stdout)
        self.assertEqual(result["checks"]["smbp"], "passed")
        warning, = result["diagnostics"]
        self.assertEqual((warning["severity"], warning["resource"]), ("warning", "%MW5"))

    def test_strict_compile_checks_the_runtime_divisor_before_publication(self):
        prefix = "#include <plc.hpp>\nvoid scan(){\n    plc::i16 divisor = plc::read_word(20);\n"
        out = self.root / "build"
        self.source.write_text(prefix + "    if(divisor != 0) plc::div_word(21,100,divisor);\n}\n")
        status, _, stderr = self.run_cli("compile", self.source, "--template", TEMPLATE, "--strict", "-o", out)
        self.assertEqual(status, 0, stderr)
        active = out.resolve(strict=True)
        before = {file.name: file.read_bytes() for file in active.iterdir()}
        self.source.write_text(prefix + "    plc::div_word(21,100,divisor);\n}\n")
        status, stdout, stderr = self.run_cli("validate", self.source, "--template", TEMPLATE, "--strict")
        self.assertEqual(status, 1, stderr or stdout)
        warning, = json.loads(stdout)["diagnostics"]
        self.assertEqual((warning["code"], warning["certainty"]), ("integer_zero_divisor", "potential"))
        self.assertEqual(warning["locations"][0]["line"], 4)
        status, _, stderr = self.run_cli("compile", self.source, "--template", TEMPLATE, "--strict", "-o", out)
        self.assertEqual(status, 1, stderr)
        self.assertIn("case.cpp:4:", stderr)
        self.assertEqual(out.resolve(strict=True), active)
        self.assertEqual({file.name: file.read_bytes() for file in active.iterdir()}, before)

    def test_strict_native_preflight_tracks_the_full_runtime_dword_divisor(self):
        safe = """#include <plc.hpp>
void scan() {
    plc::i32 divisor = plc::read_dword(20);
    if (divisor != 0) plc::div_dword(24, 100, divisor);
}
"""
        status, stdout, stderr = self.validate(safe, "--template", TEMPLATE, "--strict")
        self.assertEqual(status, 0, stderr or stdout)
        self.assertEqual(json.loads(stdout)["checks"]["smbp"], "passed")
        unsafe = """#include <plc.hpp>
void scan() {
    if (plc::read_dword(20) != 0) {
        plc::write_word(21, 0);
        plc::div_dword(24, 100, plc::read_dword(20));
    }
}
"""
        status, stdout, stderr = self.validate(unsafe, "--template", TEMPLATE, "--strict")
        self.assertEqual(status, 1, stderr or stdout)
        result = json.loads(stdout)
        self.assertEqual(result["status"], "warnings_rejected")
        warning, = result["diagnostics"]
        self.assertEqual(warning["resource"], "%MD24")
        self.assertEqual(warning["locations"][0]["line"], 5)

    def test_strict_accepts_exclusive_output_and_timer_branches(self):
        source = """#include <plc.hpp>
plc::Ton timer{0,10,1};
void scan() {
    if(plc::input(0)) {
        plc::output(0,true);
        timer.execute(plc::input(1));
    } else {
        plc::output(0,false);
        timer.execute(plc::input(2));
    }
}
"""
        status, stdout, stderr = self.validate(source, "--template", TEMPLATE, "--strict")
        self.assertEqual(status, 0, stderr or stdout)
        self.assertEqual(json.loads(stdout)["diagnostics"], [])
        out = self.root / "build"
        status, stdout, stderr = self.run_cli(
            "compile", self.source, "--template", TEMPLATE, "-o", out, "--strict"
        )
        self.assertEqual(status, 0, stderr or stdout)
        self.assertTrue((out / "program.smbp").is_file())

    def test_strict_proves_ton_and_signed_word_paths_and_rejects_an_overlap(self):
        source = """#include <plc.hpp>
plc::Ton timer{0,10,2};
void scan() {
    const plc::i16 before = plc::read_word(20);
    const bool request = before < -4;
    const bool expired = timer.update(request);
    if (!request) { plc::output(0,false); }
    if (expired) { plc::output(0,true); }
}
"""
        status, stdout, stderr = self.validate(source, "--template", TEMPLATE, "--strict")
        self.assertEqual(status, 0, stderr or stdout)
        self.assertEqual(json.loads(stdout)["coverage"]["status"], "complete")
        out = self.root / "build"
        command = ("compile", self.source, "--template", TEMPLATE, "-o", out, "--strict")
        status, _, stderr = self.run_cli(*command)
        self.assertEqual(status, 0, stderr)
        active = out.resolve(strict=True)
        artifacts = {file.name: file.read_bytes() for file in active.iterdir()}
        self.source.write_text(source.replace("if (!request)", "if (request)"))
        status, _, stderr = self.run_cli(*command)
        self.assertEqual(status, 1, stderr)
        self.assertIn("CP12", stderr)
        self.assertEqual(out.resolve(strict=True), active)
        self.assertEqual({file.name: file.read_bytes() for file in active.iterdir()}, artifacts)

    def test_compile_diagnostic_locates_the_statement_after_utf8_text(self):
        source = """// Ação, seleção, confirmação, proteção da saída
#include <plc.hpp>
void scan() {
    plc::write_output_bits_i16(32,8,0);
}
"""
        for separator in ("\n", "\r\n"):
            with self.subTest(separator=separator):
                self.source.write_bytes(source.replace("\n", separator).encode("utf-8"))
                status, stdout, stderr = self.run_cli("compile", self.source, "-o", self.root / "build")
                self.assertEqual(status, 1)
                self.assertFalse(stdout)
                self.assertIn("case.cpp:4:5: packed output span", stderr)
                self.assertFalse((self.root / "build").exists())

    def test_build_refuses_source_that_changed_while_clang_parsed_it(self):
        source = '#include <plc.hpp>\nvoid scan(){plc::output(0,true);}\n'
        self.source.write_text(source)
        run = subprocess.run

        def edit_after_parse(cmd, **kwargs):
            result = run(cmd, **kwargs)
            if "-ast-dump=json" in cmd:
                self.source.write_text(source.replace("output(0", "output(1"))
            return result

        with patch("m200.frontend.subprocess.run", side_effect=edit_after_parse):
            status, stdout, stderr = self.run_cli("compile", self.source, "-o", self.root / "build")
        self.assertEqual(status, 1)
        self.assertFalse(stdout)
        self.assertIn("source changed while Clang parsed it", stderr)
        self.assertFalse((self.root / "build").exists())
