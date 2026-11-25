"""Digital expansion, proven using the offline Machine Expert Basic fixture."""

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from xml.etree import ElementTree as ET

from m200.cli import main
from m200.il import Machine
from m200.model import CompileError, Program
from m200.project import load_project, write_project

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
    def test_official_fixture_imports_with_32_digital_outputs(self):
        provenance = json.loads(EXPANSION.with_suffix(".provenance.json").read_text())
        self.assertEqual(hashlib.sha256(EXPANSION.read_bytes()).hexdigest(), provenance["sha256"])
        self.assertEqual(Machine(load_project(EXPANSION)).step(), [False] * 32)
        self.assertEqual(Machine(load_project(NATIVE)).step(), [False] * 16)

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
