import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from m200.cli import main
from m200.frontend import compile_source
from m200.il import Machine
from m200.modbus import ModbusConfig
from m200.model import CompileError, Program
from m200.project import load_project, parse, write_project
from m200.replay_inputs import snapshot_source


TEMPLATE = Path(__file__).parent / "fixtures/official_tm200ce40t_memory.smbp"
MODBUS_TEMPLATE = Path(__file__).parent / "fixtures/official_tm200ce40t_modbus_bare_abort_read.smbp"


class CheckTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name)
        self.source = self.work / "case.cpp"
        self.trace = self.work / "trace.json"
        self.trace.write_text(json.dumps([{}, {"inputs": {"0": True}}, {}]))

    def check(self, body, *options):
        self.source.write_text('#include <plc.hpp>\n' + body)
        stdout, stderr = io.StringIO(), io.StringIO()
        args = ["check", self.source, "--trace", self.trace, *options]
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = main([str(arg) for arg in args])
        return status, stdout.getvalue(), stderr.getvalue()

    def test_template_checks_the_exported_smbp(self):
        status, stdout, stderr = self.check(
            "void scan(){plc::output(0,plc::input(0));}", "--template", TEMPLATE
        )
        self.assertEqual(status, 0, stderr)
        self.assertIs(json.loads(stdout).get("generated_smbp_vs_il"), True)

    def test_template_reports_export_limits_even_when_local_execution_agrees(self):
        body = """bool bits[2]={true};
void scan(){
    plc::i16 index=0;
    if(plc::input(0)){index=1;}
    plc::output(0,bits[index]);
}"""
        status, _, stderr = self.check(body)
        self.assertEqual(status, 0, stderr)
        status, stdout, stderr = self.check(body, "--template", TEMPLATE)
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        self.assertIn("indexed-bit functional-level mapping is unverified for SMBP", stderr)

    def test_independent_reference_reports_first_different_signed_word(self):
        reference = self.work / "independent.smbp"
        write_project(Program([["LD %I0.0", "[%MW7:=-8]"]]), TEMPLATE, reference)
        status, stdout, stderr = self.check(
            "void scan(){if(plc::input(0)){plc::write_word(7,-9);}}",
            "--template", TEMPLATE, "--reference", reference, "--watch-word", 7,
        )
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        self.assertIn("scan 2", stderr)
        self.assertIn("%MW7", stderr)
        self.assertIn("reference SMBP=-8", stderr)
        self.assertIn("original C++=-9", stderr)

    def test_reference_and_optimizer_comparison_preserve_memory_and_outputs(self):
        reference = self.work / "independent.smbp"
        write_project(Program([
            ["LD %I0.0", "[%MD4:=-32767]"],
            ["LD [%MW5=-1]", "ST %Q0.0"],
        ]), TEMPLATE, reference)
        status, stdout, stderr = self.check("""void scan(){
    if(plc::input(0)){plc::write_word(4,-32767);plc::write_word(5,-1);}
    plc::output(0,plc::read_word(5)==-1);
}""", "--template", TEMPLATE, "--reference", reference,
            "--watch-word", 4, "--watch-word", 5, "--compare-unoptimized")
        self.assertEqual(status, 0, stderr)
        report = json.loads(stdout)
        self.assertIs(report.get("reference_smbp"), True)
        self.assertIs(report.get("frontend_optimization_comparison"), True)
        self.assertEqual(report.get("watched_words"), [4, 5])

    def test_unavailable_public_word_is_rejected_before_execution(self):
        status, stdout, stderr = self.check("void scan(){}", "--watch-word", 8000)
        self.assertEqual(status, 1)
        self.assertFalse(stdout)
        self.assertIn("0..7999", stderr)

    def test_native_arithmetic_trap_reports_the_frame_that_failed(self):
        status, stdout, stderr = self.check("""void scan(){
    plc::i16 divisor=1;
    if(plc::input(0)){divisor=0;}
    plc::i16 result=plc::div_i16(2,divisor);
    plc::write_word(7,result);
}""", "--watch-word", 7)
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        self.assertIn("native reference execution failed at scan 2", stderr)

    def test_native_abort_does_not_hide_known_vm_output_difference_on_resumed_scan(self):
        reference = self.work / "restart-output.smbp"
        write_project(Program([
            ["LD %I0.1", "[%MW9:=2 / 0]"],
            ["LD %I0.1", "[%Q0.0:8:=%MW9]"],
            ["LD %S13", "AND %I0.1", "ST %Q0.15"],
        ]), TEMPLATE, reference)
        self.trace.write_text(json.dumps([
            {"dt_ms": 10}, {"timer_event": "stop", "dt_ms": 64},
            {"timer_event": "run", "inputs": {"1": True}, "dt_ms": 0},
        ]))
        replay = self.work / "same-scan-known-output"
        status, stdout, stderr = self.check("""void scan() {
    if (plc::input(1)) {
        plc::write_word(9, plc::div_i16(2,0));
        plc::write_output_bits_i16(0,8,plc::read_word(9));
    }
}""", "--reference", reference, "--watch-word", 9, "--save-counterexample", replay)
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["first_failing_scan"], 3)
        routes = record["scan_observations"]["routes"]
        self.assertEqual(routes["original C++"]["status"], "aborted")
        self.assertIsNone(routes["original C++"]["outputs"])
        ref, generated = routes["reference SMBP"], routes["generated IL"]
        self.assertEqual(ref["status"], "completed")
        self.assertEqual(generated["status"], "completed")
        self.assertEqual(ref["outputs"]["%Q0.0"], {"raw": False, "quality": "indeterminate"})
        self.assertEqual(ref["outputs"]["%Q0.0"], generated["outputs"]["%Q0.0"])
        self.assertEqual(ref["words"]["%MW9"], generated["words"]["%MW9"])
        self.assertTrue(ref["outputs"]["%Q0.15"]["raw"])
        self.assertFalse(generated["outputs"]["%Q0.15"]["raw"])
        self.assertIn("scan 3 %Q0.15: reference SMBP=True, generated IL=False", stderr)

        for path in (self.source, self.trace, reference):
            path.unlink()
        cli = Path(__file__).resolve().parents[1] / "m200c"
        reproduced = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_native_abort_does_not_hide_completed_vm_modbus_differences(self):
        cases = (
            ("cancel", [
                ["LD %I0.0", "ST %M0"], ["LD %I0.1", "ST %M1"],
                ["BLK %READ_VAR0", "LD %M0", "EXECUTE", "LD %M1", "ABORT", "END_BLK"],
            ], "Modbus transport mismatch at scan 3 for transaction 1: "
               "reference SMBP=cancel, generated IL=reply delivered"),
            ("start", [
                ["BLK %READ_VAR0", "LD %I0.2", "EXECUTE", "END_BLK"],
            ], "Modbus request count mismatch at scan 3 for transaction 1: "
               "reference SMBP=no request, generated IL=SL1/Id=1 started at scan 3"),
            ("matching", [
                ["BLK %READ_VAR0", "LD %I0.0", "EXECUTE", "END_BLK"],
            ], "native reference execution failed at scan 3"),
        )
        source = """plc::ReadVar reader{
    0, plc::Link::Serial1, 1, 1, plc::Object::DiscreteInputs, 17, 16, 100};
void scan() {
    reader.update(plc::input(0), false);
    if (plc::input(1)) { plc::write_word(9, plc::div_i16(2,0)); }
}"""
        for kind, controls, diagnostic in cases:
            with self.subTest(kind=kind):
                reference = self.work / "reference.smbp"
                write_project(Program(controls + [["LD %I0.1", "[%MW9:=2 / 0]"]],
                    communications={"%READ_VAR0": ModbusConfig(timeout_100ms=1, obj_type=1,
                        first_obj=17, quantity=16, index_data=100)}), MODBUS_TEMPLATE, reference)
                starts_earlier = kind != "start"
                self.trace.write_text(json.dumps([
                    {"dt_ms": 10}, {"dt_ms": 99, "inputs": {"0": starts_earlier}},
                    {"dt_ms": 0, "inputs": {"0": True, "1": True}},
                ]))
                replies = [{"after_ms": 99, "pdu": "02020000"}] if starts_earlier else []
                script = self.work / "modbus.json"
                script.write_text(json.dumps([{"request": "0200110010", "replies": replies}]))
                replay = self.work / f"native-abort-{kind}-replay"
                status, _, stderr = self.check(source, "--reference", reference, "--modbus-script", script,
                    "--watch-word", 9, "--watch-word", 100, "--save-counterexample", replay)
                self.assertEqual(status, 1, stderr)
                record = json.loads((replay / "replay.json").read_text())
                self.assertEqual(record["first_failing_scan"], 3)
                routes = record["scan_observations"]["routes"]
                self.assertEqual(routes["original C++"]["status"], "aborted")
                self.assertIsNone(routes["original C++"]["outputs"])
                self.assertNotIn("modbus_transport_events", routes["original C++"])
                ref, generated = routes["reference SMBP"], routes["generated IL"]
                self.assertEqual(ref["status"], "completed")
                self.assertEqual(generated["status"], "completed")
                self.assertEqual(ref["outputs"], generated["outputs"])
                self.assertEqual(ref["words"], generated["words"])
                if kind == "cancel":
                    self.assertEqual(ref["modbus_start_scans"], generated["modbus_start_scans"])
                    self.assertEqual(ref["modbus_transport_events"], [{"transaction": 1, "action": "cancel"}])
                    self.assertEqual(generated["modbus_transport_events"],
                                     [{"transaction": 1, "action": "reply delivered"}])
                elif kind == "start":
                    self.assertEqual(ref["modbus_start_scans"], [])
                    self.assertEqual(generated["modbus_start_scans"], [3])
                    self.assertEqual(ref["modbus_transport_events"], generated["modbus_transport_events"])
                else:
                    self.assertEqual(ref["modbus_start_scans"], [2])
                    self.assertEqual(ref["modbus_start_scans"], generated["modbus_start_scans"])
                    self.assertEqual(ref["modbus_transport_events"], [{"transaction": 1, "action": "reply delivered"}])
                    self.assertEqual(ref["modbus_transport_events"], generated["modbus_transport_events"])
                self.assertIn(diagnostic, stderr)

                for path in (self.source, self.trace, reference, script):
                    path.unlink()
                cli = Path(__file__).resolve().parents[1] / "m200c"
                reproduced = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                            capture_output=True, text=True, timeout=30)
                self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
                self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_failed_scan_retains_vm_writes_and_indeterminate_quality(self):
        replay = self.work / "replay"
        body = """void scan(){
    plc::i16 divisor=1;
    if(plc::input(0)){
        divisor=0;
        plc::output(0,true);
        plc::output(8,true);
        plc::write_word(7,-42);
        plc::write_word(9,plc::div_i16(2,divisor));
        plc::write_output_bits_i16(0,8,plc::read_word(9));
        plc::output(10,plc::read_word(9)==0);
    }
}"""
        status, _, stderr = self.check(
            body, "--watch-word", 7, "--watch-word", 9, "--compare-unoptimized",
            "--save-counterexample", replay,
        )
        self.assertEqual(status, 1, stderr)
        self.assertIn("native reference execution failed at scan 2", stderr)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["first_failing_scan"], 2)
        observations = record["scan_observations"]
        self.assertEqual(observations["scan"], 2)
        self.assertTrue(observations["local_faults_match"])
        vm = observations["routes"]["generated IL"]
        self.assertEqual(vm["status"], "failed")
        self.assertIn("indeterminate", vm["diagnostic"])
        self.assertEqual(vm["outputs"]["%Q0.0"], {"raw": True, "quality": "indeterminate"})
        self.assertEqual(vm["outputs"]["%Q0.8"], {"raw": True, "quality": "known"})
        self.assertEqual(vm["words"]["%MW7"], {"raw": 65494, "signed": -42, "unknown_mask": 0})
        self.assertIsNone(vm["words"]["%MW9"]["signed"])
        self.assertEqual(vm["words"]["%MW9"]["unknown_mask"], 65535)
        native = observations["routes"]["original C++"]
        self.assertEqual(native["status"], "aborted")
        self.assertIsNone(native["outputs"])
        self.assertIsNone(native["words"])

    def test_fault_in_independent_reference_reports_difference_from_completed_scan(self):
        reference = self.work / "faulting.smbp"
        write_project(Program([
            ["LD %I0.0", "[%MW7:=17]"],
            ["LD %I0.0", "[%MW8:=1 / 0]"],
            ["LD %I0.0", "AND [%MW8=0]", "ST %Q0.0"],
        ]), TEMPLATE, reference)
        replay = self.work / "reference-replay"
        status, _, stderr = self.check(
            "void scan(){if(plc::input(0)){plc::write_word(7,17);}}",
            "--reference", reference, "--watch-word", 7, "--save-counterexample", replay,
        )
        self.assertEqual(status, 1, stderr)
        self.assertIn("differential execution mismatch at scan 2", stderr)
        self.assertIn("reference SMBP=failed, generated IL=completed", stderr)
        record = json.loads((replay / "replay.json").read_text())
        routes = record["scan_observations"]["routes"]
        self.assertEqual(routes["reference SMBP"]["status"], "failed")
        self.assertEqual(routes["reference SMBP"]["words"]["%MW7"]["signed"], 17)
        self.assertEqual(routes["generated IL"]["status"], "completed")
        self.assertEqual(routes["original C++"]["status"], "completed")

    def test_local_reference_fault_does_not_hide_literal_mismatch_in_completed_routes(self):
        reference = self.work / "faulting-restart.smbp"
        write_project(Program([
            ["LD %I0.0", "[%MW7:=17]"],
            ["LD %I0.0", "[%MW8:=1 / 0]"],
            ["LD %I0.0", "AND [%MW8=0]", "ST %Q0.0"],
            ["LD %S13", "AND %I0.0", "ST %Q0.15"],
        ]), TEMPLATE, reference)
        self.trace.write_text(json.dumps([
            {"dt_ms": 10}, {"timer_event": "stop", "dt_ms": 60},
            {"timer_event": "run", "inputs": {"0": True}, "dt_ms": 0},
        ]))
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([
            {"mask": 0, "words": {"7": 0}},
            {"mask": 0, "words": {"7": 0}},
            {"mask": 1 << 15, "words": {"7": 17}, "label": "first RUN coil"},
        ]))
        replay = self.work / "completed-after-reference-fault"
        status, stdout, stderr = self.check("""void scan() {
    if (plc::input(0)) plc::write_word(7,17);
    plc::output(15,false);
}""", "--reference", reference, "--expect", expected, "--save-counterexample", replay)
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["first_failing_scan"], 3)
        snapshots = record["scan_observations"]
        self.assertFalse(snapshots["local_faults_match"])
        routes = snapshots["routes"]
        ref = routes["reference SMBP"]
        self.assertEqual(ref["status"], "failed")
        self.assertIn("indeterminate", ref["diagnostic"])
        self.assertEqual(ref["words"]["%MW7"]["signed"], 17)
        for name in ("original C++", "generated IL", "generated SMBP"):
            self.assertEqual(routes[name]["status"], "completed")
            self.assertFalse(routes[name]["outputs"]["%Q0.15"]["raw"])
        self.assertIn("scan 3 (first RUN coil) %Q0.15: expected trace=True, original C++=False", stderr)

        for path in (self.source, self.trace, reference, expected):
            path.unlink()
        cli = Path(__file__).resolve().parents[1] / "m200c"
        reproduced = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_literal_modbus_events_detect_a_shared_abort_defect_with_or_without_reference_fault(self):
        reference = self.work / "fault-before-abort.smbp"
        write_project(Program([
            ["LD %I0.1", "[%MW9:=1 / 0]"],
            ["LD %I0.1", "AND [%MW9=0]", "ST %Q0.0"],
            ["BLK %READ_VAR0", "LD %I0.0", "EXECUTE", "END_BLK"],
        ], communications={"%READ_VAR0": ModbusConfig(timeout_100ms=1, obj_type=1,
            first_obj=17, quantity=16, index_data=100)}), MODBUS_TEMPLATE, reference)
        self.trace.write_text(json.dumps([
            {"dt_ms": 10},
            {"dt_ms": 99, "inputs": {"0": True}},
            {"dt_ms": 1, "inputs": {"0": True, "1": True}},
            {"dt_ms": 0, "inputs": {"0": True}},
        ]))
        script = self.work / "modbus.json"
        script.write_text(json.dumps([{
            "request": "0200110010",
            "replies": [{"after_ms": 99, "pdu": "02020000"}, {"after_ms": 100, "pdu": "02020000"}],
        }]))
        expected = self.work / "expected.json"
        rows = [{"mask": 0, "words": {"100": 0}, "modbus_events": []} for _ in range(4)]
        rows[2].update(label="operator abort with reply already due",
                       modbus_events=[{"transaction": 1, "action": "cancel"}])
        expected.write_text(json.dumps(rows))
        body = """plc::ReadVar reader{
    0, plc::Link::Serial1, 1, 1, plc::Object::DiscreteInputs, 17, 16, 100};
void scan() { reader.update(plc::input(0), false); }
"""
        options = ("--template", MODBUS_TEMPLATE, "--modbus-script", script, "--watch-word", 100)
        status, stdout, stderr = self.check(body, *options)
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["modbus_replay"], {"transactions": 1, "ignored_replies": 1})
        for use_reference in (False, True):
            with self.subTest(reference_fault=use_reference):
                replay = self.work / ("literal-events-mixed" if use_reference else "literal-events-shared")
                reference_options = ("--reference", reference) if use_reference else ()
                status, _, stderr = self.check(body, *options, *reference_options, "--expect", expected,
                                               "--save-counterexample", replay)
                self.assertEqual(status, 1, stderr)
                self.assertIn("Modbus transport mismatch at scan 3 (operator abort with reply already due) "
                              "for transaction 1: expected trace=cancel, original C++=reply delivered", stderr)
                record = json.loads((replay / "replay.json").read_text())
                self.assertEqual(record["frames"], 4)
                self.assertEqual(record["first_failing_scan"], 3)
                routes = record["scan_observations"]["routes"]
                self.assertEqual(routes["original C++"]["modbus_transport_events"],
                                 [{"transaction": 1, "action": "reply delivered"}])
                self.assertEqual(routes["generated IL"]["modbus_transport_events"],
                                 routes["original C++"]["modbus_transport_events"])
                if use_reference:
                    self.assertEqual(routes["reference SMBP"]["status"], "failed")
        fixed = body.replace(", false", ", plc::input(1)")
        status, stdout, stderr = self.check(fixed, *options, "--expect", expected)
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["modbus_replay"], {"transactions": 1, "ignored_replies": 2})

        replay = self.work / "literal-events-mixed"
        record = json.loads((replay / "replay.json").read_text())
        for path in (self.source, self.trace, reference, script, expected):
            path.unlink()
        cli = Path(__file__).resolve().parents[1] / "m200c"
        reproduced = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_literal_modbus_events_preserve_callback_order_within_a_transaction(self):
        self.trace.write_text(json.dumps([
            {"dt_ms": 10}, {"inputs": {"0": True}, "dt_ms": 10}, {"inputs": {"0": True}},
        ]))
        script = self.work / "malformed-reply.json"
        script.write_text(json.dumps([{
            "request": "0200110010", "replies": [{"after_ms": 10, "pdu": "020100"}],
        }]))
        expected = self.work / "expected.json"
        body = """plc::ReadVar reader{
    0, plc::Link::Serial1, 1, 1, plc::Object::DiscreteInputs, 17, 16, 100};
void scan() { reader.update(plc::input(0), false); }
"""
        delivered = {"transaction": 1, "action": "reply delivered"}
        canceled = {"transaction": 1, "action": "cancel"}
        for events, expected_status in (([delivered, canceled], 0), ([canceled, delivered], 1)):
            with self.subTest(events=events):
                expected.write_text(json.dumps([{"mask": 0}, {"mask": 0}, {"mask": 0, "modbus_events": events}]))
                status, _, stderr = self.check(body, "--modbus-script", script, "--expect", expected)
                self.assertEqual(status, expected_status, stderr)
                if expected_status:
                    self.assertIn("expected trace=cancel, reply delivered, original C++=reply delivered, cancel",
                                  stderr)

    def test_terminal_vm_modbus_effects_are_checked_against_literal_contracts(self):
        source = """plc::ReadVar reader{
    0, plc::Link::Serial1, 1, 1, plc::Object::DiscreteInputs, 17, 16, 100};
void scan() {
    reader.update(plc::input(0), false);
    if (plc::input(1)) {
        plc::div_word(9, 1, plc::read_word(13));
        plc::output(0, plc::read_word(9) == 0);
    }
}
"""
        cli = Path(__file__).resolve().parents[1] / "m200c"
        cases = (
            ("modbus_starts", [{"link": "SL1", "id": 1}],
             "Modbus start contract mismatch at scan 2", "modbus_targets"),
            ("modbus_events", [{"transaction": 1, "action": "reply delivered", "reply": 1}],
             "Modbus transport mismatch at scan 3", "modbus_transport_events"),
        )
        for field, effect, mismatch, observed_field in cases:
            with self.subTest(field=field):
                script = self.work / "script.json"
                script.write_text(json.dumps([{
                    "request": "0200110010", "replies": [{"after_ms": 10, "pdu": "02020000"}],
                }]))
                frames = [{}]
                if field == "modbus_events":
                    frames.append({"inputs": {"0": True}})
                frames.append({"inputs": {"0": True, "1": True}})
                self.trace.write_text(json.dumps(frames))
                scan = len(frames)
                expected = self.work / "expected.json"
                rows = [{"mask": 0} for _ in frames]
                options = ("--modbus-script", script, "--expect", expected, "--compare-unoptimized")

                rows[-1][field] = effect
                expected.write_text(json.dumps(rows))
                status, _, stderr = self.check(source, *options)
                self.assertEqual(status, 1, stderr)
                self.assertIn(f"native reference execution failed at scan {scan}", stderr)

                rows[-1][field] = []
                expected.write_text(json.dumps(rows))
                replay = self.work / field
                status, stdout, stderr = self.check(source, *options, "--save-counterexample", replay)
                self.assertEqual(status, 1, stderr)
                self.assertFalse(stdout)
                record = json.loads((replay / "replay.json").read_text())
                self.assertEqual(record["first_failing_scan"], scan)
                observations = record["scan_observations"]
                routes = observations["routes"]
                self.assertTrue(observations["local_faults_match"])
                self.assertEqual(routes["original C++"]["status"], "aborted")
                self.assertIsNone(routes["original C++"]["outputs"])
                self.assertNotIn("modbus_transport_events", routes["original C++"])
                for route in ("generated IL", "IL without frontend optimizations"):
                    self.assertEqual(routes[route]["status"], "failed")
                    self.assertIn("division by zero", routes[route]["diagnostic"])
                    self.assertEqual(routes[route][observed_field], [
                        {key: value for key, value in item.items() if key != "reply"} for item in effect
                    ])
                self.assertIn(mismatch, stderr)
                self.assertIn("generated IL=", stderr)

                for path in (self.source, self.trace, expected, script):
                    path.unlink()
                reproduced = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                            capture_output=True, text=True, timeout=30)
                self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
                self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_later_native_abort_does_not_hide_earlier_local_difference(self):
        reference = self.work / "different.smbp"
        write_project(Program([["LD 1", "ST %Q0.0"]]), TEMPLATE, reference)
        replay = self.work / "earlier-replay"
        status, _, stderr = self.check("""void scan(){
    plc::i16 divisor = 1;
    if (plc::input(0)) { divisor = 0; }
    plc::write_word(7, plc::div_i16(2, divisor));
    plc::output(0, plc::read_word(7) == 0);
}""", "--reference", reference, "--save-counterexample", replay)
        self.assertEqual(status, 1, stderr)
        self.assertIn("scan 1 %Q0.0: reference SMBP=True, original C++=False", stderr)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["first_failing_scan"], 1)
        self.assertEqual(record["frames"], 1)
        native = record["scan_observations"]["routes"]["original C++"]
        self.assertEqual(native["status"], "completed")
        self.assertIs(native["outputs"]["%Q0.0"]["raw"], False)
        cli = Path(__file__).resolve().parents[1] / "m200c"
        rerun = subprocess.run([str(cli), *record["argv"]], cwd=replay, capture_output=True,
                               text=True, timeout=30)
        self.assertEqual(rerun.returncode, 1)
        self.assertIn("scan 1 %Q0.0: reference SMBP=True, original C++=False", rerun.stderr)

    def test_later_native_abort_does_not_hide_a_miscompiled_earlier_scan(self):
        replay = self.work / "compiler-mutation-replay"
        body = """void scan(){
    plc::i16 divisor = 1;
    if (plc::input(0)) { divisor = 0; }
    plc::write_word(7, plc::div_i16(2, divisor));
    plc::output(0, plc::read_word(7) == 2);
}"""
        mutant = self.work / "mutant.cpp"
        mutant.write_text("#include <plc.hpp>\n" + body.replace("== 2", "== 3"))

        # Inject the same lowering error into all compiler variants. The
        # original SDK execution is the only independent source of truth.
        def compile_mutant(_source, **options):
            return compile_source(mutant, **options)

        with patch("m200.check.compile_source", compile_mutant):
            status, stdout, stderr = self.check(
                body, "--compare-unoptimized", "--watch-word", 7,
                "--save-counterexample", replay,
            )
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        self.assertIn("scan 1 %Q0.0: original C++=True, reconstructed IL C++=False", stderr)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["first_failing_scan"], 1)
        self.assertEqual(record["frames"], 1)
        routes = record["scan_observations"]["routes"]
        self.assertIs(routes["original C++"]["outputs"]["%Q0.0"]["raw"], True)
        self.assertIs(routes["generated IL"]["outputs"]["%Q0.0"]["raw"], False)
        self.assertEqual(routes["original C++"]["words"]["%MW7"]["signed"], 2)

    def test_fault_effect_comparison_uses_words_requested_for_that_scan(self):
        reference = self.work / "partial.smbp"
        write_project(Program([
            ["LD %I0.0", "[%MW8:=1]"],
            ["LD %I0.0", "[%MW9:=1 / 0]"],
            ["LD %I0.0", "AND [%MW9=0]", "ST %Q0.0"],
        ]), TEMPLATE, reference)
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([{"mask": 0}, {"mask": 0}, {"mask": 0, "words": {"8": 0}}]))
        body = """void scan(){
    if (plc::input(0)) {
        plc::write_word(8,2);
        plc::write_word(9,plc::div_i16(1,0));
        plc::output(0,plc::read_word(9)==0);
    }
}"""
        for watched, match in (((), True), (("--watch-word", 8), False)):
            with self.subTest(watched=watched):
                replay = self.work / ("unwatched" if match else "watched")
                status, _, stderr = self.check(body, "--reference", reference, "--expect", expected,
                                               "--save-counterexample", replay, *watched)
                self.assertEqual(status, 1, stderr)
                observations = json.loads((replay / "replay.json").read_text())["scan_observations"]
                self.assertEqual(observations["local_faults_match"], match)
                words = observations["routes"]["generated IL"]["words"]
                if match:
                    self.assertEqual(words, {})
                else:
                    self.assertEqual(words["%MW8"]["signed"], 2)
                    self.assertIn("different diagnostics or partial effects", stderr)

    def test_failed_routes_compare_raw_output_even_when_its_quality_is_indeterminate(self):
        reference = self.work / "partial.smbp"
        write_project(Program([
            ["LD 1", "ST %Q0.0"],
            ["LD 1", "[%MW9:=1 / 0]"],
            ["LD 1", "[%Q0.0:8:=%MW9]"],
            ["LD [%MW9=0]", "ST %Q0.8"],
        ]), TEMPLATE, reference)
        replay = self.work / "replay"
        status, _, stderr = self.check("""void scan(){
    plc::output(0,false);
    plc::div_word(9,1,0);
    plc::write_output_bits_i16(0,8,plc::read_word(9));
    plc::output(8,plc::read_word(9)==0);
}""", "--reference", reference, "--save-counterexample", replay)
        self.assertEqual(status, 1, stderr)
        observed = json.loads((replay / "replay.json").read_text())["scan_observations"]
        self.assertEqual(observed["routes"]["reference SMBP"]["outputs"]["%Q0.0"],
                         {"raw": True, "quality": "indeterminate"})
        self.assertEqual(observed["routes"]["generated IL"]["outputs"]["%Q0.0"],
                         {"raw": False, "quality": "indeterminate"})
        self.assertFalse(observed["local_faults_match"])

    def test_different_indeterminate_origins_at_native_abort_are_replayable(self):
        cases = (
            ("word-failed", False, True),
            ("output-failed", True, True),
            ("word-completed", False, False),
        )
        for name, packed, local_fault in cases:
            with self.subTest(case=name):
                reference = self.work / f"{name}.smbp"
                rungs = [
                    ["LD %I0.0", "[%MW14:=-1]"],
                    ["LD %I0.0", "[%MW8:=SQRT(%MW14)]"],
                ]
                writes = []
                watched = ("--watch-word", 8)
                address, contact, read = "%MW8", "[%MW8=0]", "plc::read_word(8)==0"
                if packed:
                    rungs.append(["LD %I0.0", "[%Q0.0:8:=%MW8]"])
                    writes.append("plc::write_output_bits_i16(0,8,plc::read_word(8));")
                    watched = ()
                    address, contact, read = "%Q0.0", "%Q0.0", 'plc::read_bit("%Q0.0")'
                if local_fault:
                    rungs.extend([
                        ["LD %I0.0", "[%MW9:=1 / %MW13]"],
                        ["LD %I0.0", "AND [%MW9=0]", "ST %Q0.8"],
                    ])
                    writes.extend([
                        "plc::div_word(9,1,plc::read_word(13));",
                        "plc::output(8,plc::read_word(9)==0);",
                    ])
                rungs.append(["LDN %I0.0", f"AND {contact}", "ST %Q0.8"])
                write_project(Program(rungs), TEMPLATE, reference)
                self.trace.write_text(json.dumps([{"inputs": {"0": True}}, {}]))
                replay = self.work / name
                division = ("plc::div_word(8,1,plc::read_word(13));" if local_fault
                            else "plc::write_word(8,plc::div_i16(1,0));")
                body = f"""void scan(){{
    if (plc::input(0)) {{
        plc::write_word(14,-1);
        {division}
        {' '.join(writes)}
    }} else {{
        plc::output(8,{read});
    }}
}}"""
                status, _, stderr = self.check(body, "--reference", reference, *watched,
                                               "--save-counterexample", replay)
                self.assertEqual(status, 1, stderr)
                record = json.loads((replay / "replay.json").read_text())
                self.assertEqual(record["first_failing_scan"], 1)
                observations = record["scan_observations"]
                routes = observations["routes"]
                self.assertEqual(routes["original C++"]["status"], "aborted")
                ref, generated = routes["reference SMBP"], routes["generated IL"]
                for field in ("outputs", "words"):
                    self.assertEqual(ref[field], generated[field])
                if local_fault:
                    self.assertEqual(ref["diagnostic"], generated["diagnostic"])
                    self.assertFalse(observations["local_faults_match"], stderr)
                    self.assertIn("different diagnostics or partial effects", stderr)
                else:
                    self.assertEqual(ref["status"], "completed")
                    self.assertEqual(generated["status"], "completed")
                    self.assertIn(f"local image mismatch at scan 1 {address}", stderr)
                self.assertEqual(ref["indeterminate_origins"][address], "negative integer square root")
                self.assertEqual(generated["indeterminate_origins"][address], "integer division by zero")

                for program, reason in (
                    (load_project(reference), "negative integer square root"),
                    (compile_source(self.source), "integer division by zero"),
                ):
                    machine = Machine(program)
                    if local_fault:
                        with self.assertRaisesRegex(CompileError, "integer division by zero"):
                            machine.step({0: True})
                    else:
                        machine.step({0: True})
                    with self.assertRaisesRegex(CompileError, reason):
                        machine.step()

                for path in (self.source, self.trace, reference):
                    path.unlink()
                cli = Path(__file__).resolve().parents[1] / "m200c"
                reproduced = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                            capture_output=True, text=True, timeout=30)
                self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
                self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_same_vm_fault_compares_modbus_transport_effects_before_abort(self):
        reference = self.work / "partial-modbus.smbp"
        write_project(Program([
            ["LD %I0.0", "ST %M0"], ["LD %I0.1", "ST %M1"],
            ["BLK %READ_VAR0", "LD %M0", "EXECUTE", "LD %M1", "ABORT", "END_BLK"],
            ["LD %I0.1", "[%MW9:=1 / 0]"],
            ["LD %I0.1", "AND [%MW9=0]", "ST %Q0.0"],
        ], communications={"%READ_VAR0": ModbusConfig(timeout_100ms=1, obj_type=1,
            first_obj=17, quantity=16, index_data=100)}), MODBUS_TEMPLATE, reference)
        self.trace.write_text(json.dumps([
            {"dt_ms": 10}, {"dt_ms": 99, "inputs": {"0": True}},
            {"dt_ms": 0, "inputs": {"0": True, "1": True}},
        ]))
        script = self.work / "modbus.json"
        script.write_text(json.dumps([{
            "request": "0200110010", "replies": [{"after_ms": 99, "pdu": "02020000"}],
        }]))
        replay = self.work / "partial-modbus-replay"
        status, stdout, stderr = self.check("""plc::ReadVar reader{
    0, plc::Link::Serial1, 1, 1, plc::Object::DiscreteInputs, 17, 16, 100};
void scan() {
    reader.update(plc::input(0), false);
    if (plc::input(1)) {
        plc::div_word(9,1,0);
        plc::output(0,plc::read_word(9) == 0);
    }
}""", "--reference", reference, "--modbus-script", script,
            "--watch-word", 9, "--watch-word", 100, "--save-counterexample", replay)
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["first_failing_scan"], 3)
        observed = record["scan_observations"]
        first, second = (observed["routes"][name] for name in ("reference SMBP", "generated IL"))
        for field in ("diagnostic", "outputs", "words"):
            self.assertEqual(first[field], second[field])
        self.assertEqual(first["modbus_transport_events"], [{"transaction": 1, "action": "cancel"}])
        self.assertEqual(second["modbus_transport_events"], [{"transaction": 1, "action": "reply delivered"}])
        self.assertFalse(observed["local_faults_match"])
        self.assertIn("Modbus transport mismatch at scan 3 for transaction 1: "
                      "reference SMBP=cancel, generated IL=reply delivered", stderr)

        for path in (self.source, self.trace, reference, script):
            path.unlink()
        cli = Path(__file__).resolve().parents[1] / "m200c"
        reproduced = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_same_vm_fault_compares_requests_started_before_abort(self):
        reference = self.work / "fault-before-request.smbp"
        write_project(Program([
            ["LD %I0.1", "[%MW9:=1 / 0]"],
            ["LD %I0.1", "AND [%MW9=0]", "ST %Q0.0"],
            ["BLK %READ_VAR0", "LD %I0.0", "EXECUTE", "END_BLK"],
        ], communications={"%READ_VAR0": ModbusConfig(timeout_100ms=1, obj_type=1,
            first_obj=17, quantity=16, index_data=100)}), MODBUS_TEMPLATE, reference)
        self.trace.write_text(json.dumps([{}, {}, {"inputs": {"0": True, "1": True}}]))
        script = self.work / "modbus.json"
        script.write_text(json.dumps([{"request": "0200110010", "replies": []}]))
        replay = self.work / "started-before-fault"
        status, _, stderr = self.check("""plc::ReadVar reader{
    0, plc::Link::Serial1, 1, 1, plc::Object::DiscreteInputs, 17, 16, 100};
void scan() {
    reader.update(plc::input(0), false);
    if (plc::input(1)) {
        plc::div_word(9,1,0);
        plc::output(0,plc::read_word(9) == 0);
    }
}""", "--reference", reference, "--modbus-script", script,
            "--watch-word", 9, "--watch-word", 100, "--save-counterexample", replay)
        self.assertEqual(status, 1, stderr)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["first_failing_scan"], 3)
        observed = record["scan_observations"]
        routes = observed["routes"]
        first, second = routes["reference SMBP"], routes["generated IL"]
        for field in ("diagnostic", "outputs", "words", "modbus_transport_events"):
            self.assertEqual(first[field], second[field])
        self.assertEqual(first["modbus_start_scans"], [])
        self.assertEqual(second["modbus_start_scans"], [3])
        self.assertEqual(second["modbus_targets"], [{"link": "SL1", "id": 1}])
        self.assertEqual(routes["original C++"]["status"], "aborted")
        self.assertIsNone(routes["original C++"]["outputs"])
        self.assertFalse(observed["local_faults_match"])
        self.assertIn("Modbus request count mismatch at scan 3 for transaction 1: "
                      "reference SMBP=no request, generated IL=SL1/Id=1 started at scan 3", stderr)

        for path in (self.source, self.trace, reference, script):
            path.unlink()
        cli = Path(__file__).resolve().parents[1] / "m200c"
        reproduced = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_resumed_fault_compares_arithmetic_status_after_stop_on_modbus_deadline(self):
        reference = self.work / "restart-clears-arithmetic-status.smbp"
        write_project(Program([
            ["BLK %READ_VAR0", "LD %I0.0", "EXECUTE", "END_BLK"],
            ["LD %I0.1", "[%MW9:=1 / 0]"],
            ["LD %S13", "R %S18"],
            ["LD %I0.1", "AND [%MW9=0]", "ST %Q0.0"],
        ], communications={"%READ_VAR0": ModbusConfig(timeout_100ms=1, obj_type=1,
            first_obj=17, quantity=16, index_data=100)}), MODBUS_TEMPLATE, reference)
        self.trace.write_text(json.dumps([
            {"dt_ms": 10},
            {"dt_ms": 100, "inputs": {"0": True}},
            {"dt_ms": 1, "inputs": {"0": True}, "timer_event": "stop"},
            {"dt_ms": 0, "inputs": {"0": True, "1": True}, "timer_event": "run"},
        ]))
        script = self.work / "modbus.json"
        script.write_text(json.dumps([{
            "request": "0200110010", "replies": [{"after_ms": 100, "pdu": "02020000"}],
        }]))
        replay = self.work / "restarted-fault"
        status, _, stderr = self.check("""plc::ReadVar reader{
    0, plc::Link::Serial1, 1, 1, plc::Object::DiscreteInputs, 17, 16, 100};
void scan() {
    reader.update(plc::input(0), false);
    if (plc::input(1)) {
        plc::div_word(9,1,0);
        plc::output(0,plc::read_word(9) == 0);
    }
}""", "--reference", reference, "--modbus-script", script, "--compare-unoptimized",
            "--watch-word", 9, "--watch-word", 100, "--save-counterexample", replay)
        self.assertEqual(status, 1, stderr)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["first_failing_scan"], 4)
        observed = record["scan_observations"]
        first, second = (observed["routes"][name] for name in ("reference SMBP", "generated IL"))
        for field in ("diagnostic", "outputs", "words", "modbus_targets", "modbus_start_scans",
                      "modbus_transport_events"):
            self.assertEqual(first[field], second[field])
        self.assertEqual(first["modbus_start_scans"], [2])
        self.assertFalse(observed["local_faults_match"])
        self.assertEqual(first["arithmetic_status"], {"%S17": False, "%S18": False, "%S20": False, "%SW17": 0})
        self.assertEqual(second["arithmetic_status"], {**first["arithmetic_status"], "%S18": True})
        self.assertIn("%S18: reference SMBP=False, generated IL=True", stderr)

        for path in (self.source, self.trace, reference, script):
            path.unlink()
        cli = Path(__file__).resolve().parents[1] / "m200c"
        reproduced = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_opt_in_completed_cpu_status_finds_hidden_restart_difference(self):
        reference = self.work / "completed-restart.smbp"
        write_project(Program([
            ["BLK %READ_VAR0", "LD %I0.0", "EXECUTE", "END_BLK"],
            ["LD %I0.1", "[%MW9:=1 / 0]"],
            ["LD %I0.1", "[%SW17:=-1]"],
            ["LD %S13", "R %S18"],
        ], communications={"%READ_VAR0": ModbusConfig(timeout_100ms=1, obj_type=1,
            first_obj=17, quantity=16, index_data=100)}), MODBUS_TEMPLATE, reference)
        self.trace.write_text(json.dumps([
            {"dt_ms": 10},
            {"dt_ms": 100, "inputs": {"0": True, "1": True}},
            {"dt_ms": 1, "inputs": {"0": True}, "timer_event": "stop"},
            {"dt_ms": 0, "inputs": {"0": True}, "timer_event": "run"},
        ]))
        script = self.work / "modbus.json"
        script.write_text(json.dumps([{
            "request": "0200110010", "replies": [{"after_ms": 100, "pdu": "02020000"}],
        }]))
        body = """plc::ReadVar reader{
    0, plc::Link::Serial1, 1, 1, plc::Object::DiscreteInputs, 17, 16, 100};
void scan() {
    reader.update(plc::input(0), false);
    if (plc::input(1)) {
        plc::div_word(9,1,0);
        plc::write_system_word(17,-1);
    }
}"""
        options = ("--reference", reference, "--modbus-script", script,
                   "--watch-word", 100, "--compare-unoptimized")
        status, stdout, stderr = self.check(body, *options)
        self.assertEqual(status, 0, stderr)
        report = json.loads(stdout)
        self.assertNotIn("watched_status", report)
        self.assertEqual(report["modbus_replay"], {"transactions": 1, "ignored_replies": 1})

        expected = self.work / "expected.json"
        expected.write_text(json.dumps([
            {"mask": 0},
            {"mask": 0, "status": {"%S18": True, "%SW17": 65535}},
            {"mask": 0, "status": {"%S18": True}},
            {"mask": 0, "status": {"%S17": False, "%S18": False, "%S20": False, "%SW17": 65535},
             "label": "first RUN clears arithmetic error separately"},
        ]))
        replay = self.work / "completed-status-replay"
        status, _, stderr = self.check(body, *options, "--expect", expected, "--save-counterexample", replay)
        self.assertEqual(status, 1, stderr)
        self.assertIn("scan 4 (first RUN clears arithmetic error separately) %S18: "
                      "reference SMBP=False, original C++=True", stderr)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["first_failing_scan"], 4)
        routes = record["scan_observations"]["routes"]
        ref, generated = routes["reference SMBP"], routes["generated IL"]
        self.assertEqual(ref["status"], "completed")
        self.assertEqual(generated["status"], "completed")
        for field in ("outputs", "words", "modbus_targets", "modbus_start_scans", "modbus_transport_events"):
            self.assertEqual(ref[field], generated[field])
        self.assertEqual(ref["arithmetic_status"], {"%S17": False, "%S18": False, "%S20": False, "%SW17": 65535})
        self.assertEqual(generated["arithmetic_status"], {**ref["arithmetic_status"], "%S18": True})
        self.assertEqual(routes["original C++"]["arithmetic_status"], generated["arithmetic_status"])

        for path in (self.source, self.trace, reference, script, expected):
            path.unlink()
        cli = Path(__file__).resolve().parents[1] / "m200c"
        reproduced = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_completed_scan_does_not_treat_indeterminate_output_as_its_raw_bit(self):
        reference = self.work / "indeterminate-output.smbp"
        write_project(Program([
            ["LD 1", "[%MW9:=1 / 0]"],
            ["LD 1", "[%Q0.0:8:=%MW9]"],
        ]), TEMPLATE, reference)
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([{"mask": 0, "label": "known OFF required"}] + [{"mask": 0}] * 2))
        replay = self.work / "replay"
        status, stdout, stderr = self.check(
            "void scan(){}", "--reference", reference, "--expect", expected,
            "--save-counterexample", replay,
        )
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        self.assertIn("scan 1 (known OFF required) %Q0.0: expected trace=False, "
                      "reference SMBP=indeterminate", stderr)
        observed = json.loads((replay / "replay.json").read_text())["scan_observations"]
        reference_observation = observed["routes"]["reference SMBP"]
        self.assertEqual(reference_observation["status"], "completed")
        self.assertEqual(reference_observation["outputs"]["%Q0.0"],
                         {"raw": False, "quality": "indeterminate"})
        self.assertEqual(observed["routes"]["generated IL"]["outputs"]["%Q0.0"],
                         {"raw": False, "quality": "known"})

    def test_partial_word_quality_checks_native_mask_and_known_bits_before_stop(self):
        expansion = self.work / "expansion.smbp"
        fixture = Path(__file__).parent / "fixtures/official_tm200ce40t_tm3dq16t.smbp"
        expansion.write_bytes(fixture.read_bytes())
        self.trace.write_text(json.dumps([
            {"dt_ms": 7},
            {"dt_ms": 13, "inputs": {"0": True}},
            {"dt_ms": 0, "inputs": {"0": True, "1": True}},
            {"dt_ms": 37, "inputs": {"0": True}, "timer_event": "stop"},
            {"dt_ms": 5, "inputs": {"0": True}, "timer_event": "run"},
            {"dt_ms": 11, "inputs": {"0": True, "2": True}},
            {"dt_ms": 17},
            {"dt_ms": 1, "inputs": {"0": True}},
        ]))
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([
            {"mask": 0, "words": {"20": 0}},
            {"mask": 1 << 31, "words": {"20": 0}},
            {"mask": 0, "indeterminate_words": {"20": 65534}, "label": "repair only the interlock bit"},
            {"mask": 0, "indeterminate_words": {"20": 65534}, "label": "STOP retains the partial word"},
            {"mask": 0, "indeterminate_words": {"20": 65534}, "label": "RUN with START held"},
            {"mask": 0, "words": {"20": 7}},
            {"mask": 0, "words": {"20": 7}},
            {"mask": 1 << 31, "words": {"20": 7}, "label": "fresh START rearms the last expansion output"},
        ]))
        body = """void scan() {
    if (plc::input_rising(0)) plc::output(31, true);
    if (plc::input(1)) {
        plc::div_word(20, 1, 0);
#ifdef PLC_NATIVE
        plc::write_word_bit(20, NATIVE_BIT, NATIVE_VALUE);
#else
        plc::write_word_bit(20, 0, true);
#endif
        plc::output(31, false);
    }
    if (plc::input(2)) plc::write_word(20, 7);
}"""
        options = ("--template", expansion, "--expect", expected, "--compare-unoptimized", "--compare-unshared")
        baseline = body.replace("NATIVE_BIT", "0").replace("NATIVE_VALUE", "true")
        status, stdout, stderr = self.check(baseline, *options)
        self.assertEqual(status, 0, stderr)
        report = json.loads(stdout)
        self.assertEqual(report["frames"], 8)
        self.assertTrue(report["original_cpp_vs_il"])
        self.assertTrue(report["generated_smbp_vs_il"])

        mutations = [
            ("wrong-mask", "15", "true", "unknown mask", "expected trace=65534, original C++=32767", 32768, 32767),
            ("wrong-value", "0", "false", "known bits", "generated IL=1, original C++=0", 0, 65534),
        ]
        saved = []
        for name, bit, value, field, difference, raw, mask in mutations:
            with self.subTest(mutation=name):
                replay = self.work / name
                changed = body.replace("NATIVE_BIT", bit).replace("NATIVE_VALUE", value)
                status, _, stderr = self.check(changed, *options, "--save-counterexample", replay)
                self.assertEqual(status, 1, stderr)
                self.assertIn(f"scan 3 (repair only the interlock bit) %MW20 {field}: {difference}", stderr)
                record = json.loads((replay / "replay.json").read_text())
                self.assertEqual(record["first_failing_scan"], 3)
                routes = record["scan_observations"]["routes"]
                self.assertEqual(routes["original C++"]["status"], "completed")
                self.assertEqual(routes["original C++"]["words"]["%MW20"],
                                 {"raw": raw, "signed": None, "unknown_mask": mask})
                self.assertEqual(routes["generated IL"]["words"]["%MW20"],
                                 {"raw": 1, "signed": None, "unknown_mask": 65534})
                saved.append((replay, record))

        for original in (self.source, self.trace, expansion, expected):
            original.unlink()
        cli = Path(__file__).resolve().parents[1] / "m200c"
        for replay, record in saved:
            result = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stderr.strip(), record["diagnostic"])

    def test_watched_word_quality_catches_divergence_before_modbus_repairs_it(self):
        from examples.compiler_reliability.modbus_replay.make_tm3_retry_template import write_template

        template = write_template(self.work / "tm3-serial.smbp")
        self.trace.write_text(json.dumps([
            {"dt_ms": 0},
            {"dt_ms": 98, "inputs": {"0": True}},
            {"dt_ms": 1, "inputs": {"0": True, "1": True}},
            {"dt_ms": 0, "inputs": {"0": True}},
            {"dt_ms": 0},
        ]))
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([
            {"mask": 0, "words": {"20": 0}, "modbus_starts": [], "modbus_events": []},
            {"mask": 1, "words": {"20": 0}, "modbus_starts": [{"link": "SL1", "id": 1}], "modbus_events": []},
            {"mask": 1, "indeterminate_outputs": 0, "status": {"%S18": True},
             "label": "partial repair before reply", "modbus_starts": [], "modbus_events": []},
            {"mask": 0x80010002, "words": {"20": -32767}, "modbus_starts": [],
             "modbus_events": [{"transaction": 1, "action": "reply delivered", "reply": 1}]},
            {"mask": 0x80010000, "words": {"20": -32767}, "modbus_starts": [], "modbus_events": []},
        ]))
        script = self.work / "modbus.json"
        script.write_text(json.dumps([
            {"request": "0200110010", "replies": [{"after_ms": 99, "pdu": "02020180"}]},
        ]))
        body = """plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
    plc::Object::DiscreteInputs, 17, 16, 20};
void scan() {
    reader.update(plc::input(0), false);
    if (plc::input(1)) {
        plc::div_word(20, 1, 0);
#ifdef PLC_NATIVE
        plc::write_word_bit(20, NATIVE_BIT, NATIVE_VALUE);
#else
        plc::write_word_bit(20, 0, true);
#endif
    }
    if (reader.done()) plc::write_output_bits_i16(16, 16, plc::read_word(20));
    plc::output(0, reader.busy());
    plc::output(1, reader.done());
}"""
        options = ("--template", template, "--expect", expected, "--modbus-script", script,
                   "--watch-word", 20, "--compare-unoptimized", "--compare-unshared")
        status, stdout, stderr = self.check(body.replace("NATIVE_BIT", "0").replace("NATIVE_VALUE", "true"), *options)
        self.assertEqual(status, 0, stderr)
        report = json.loads(stdout)
        self.assertEqual(report["frames"], 5)
        self.assertEqual(report["modbus_replay"], {"transactions": 1, "ignored_replies": 0})

        saved = []
        for name, bit, value, field, expected_values, raw, mask in (
            ("wrong-mask", "15", "true", "unknown mask", "generated IL=65534, original C++=32767", 32768, 32767),
            ("wrong-value", "0", "false", "known bits", "generated IL=1, original C++=0", 0, 65534),
        ):
            with self.subTest(mutation=name):
                replay = self.work / name
                changed = body.replace("NATIVE_BIT", bit).replace("NATIVE_VALUE", value)
                status, _, stderr = self.check(changed, *options, "--save-counterexample", replay)
                self.assertEqual(status, 1, stderr)
                self.assertIn(f"scan 3 (partial repair before reply) %MW20 {field}: {expected_values}", stderr)
                record = json.loads((replay / "replay.json").read_text())
                self.assertEqual(record["first_failing_scan"], 3)
                self.assertEqual(record["frames"], 5)
                routes = record["scan_observations"]["routes"]
                native, generated = routes["original C++"], routes["generated IL"]
                self.assertEqual(native["words"]["%MW20"], {"raw": raw, "signed": None, "unknown_mask": mask})
                self.assertEqual(generated["words"]["%MW20"], {"raw": 1, "signed": None, "unknown_mask": 65534})
                for candidate in (native, generated):
                    self.assertEqual(candidate["status"], "completed")
                    self.assertTrue(candidate["outputs"]["%Q0.0"]["raw"])
                    self.assertFalse(candidate["outputs"]["%Q1.15"]["raw"])
                    self.assertEqual(candidate["modbus_start_scans"], [2])
                    self.assertEqual(candidate["modbus_transport_events"], [])
                saved.append((replay, record))

        for original in (self.source, self.trace, template, expected, script):
            original.unlink()
        cli = Path(__file__).resolve().parents[1] / "m200c"
        for replay, record in saved:
            result = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stderr.strip(), record["diagnostic"])

    def test_declared_fault_replays_through_expansion_stop_and_deliberate_rearm(self):
        expansion = self.work / "expansion.smbp"
        fixture = Path(__file__).parent / "fixtures/official_tm200ce40t_tm3dq16t.smbp"
        expansion.write_bytes(fixture.read_bytes())
        self.trace.write_text(json.dumps([
            {"dt_ms": 10},
            {"inputs": {"0": True}, "dt_ms": 10},
            {"inputs": {"0": True, "1": True}, "dt_ms": 0},
            {"inputs": {"0": True}, "timer_event": "stop", "dt_ms": 37},
            {"inputs": {"0": True}, "timer_event": "run", "dt_ms": 7},
            {"inputs": {"0": True, "3": True}, "dt_ms": 13},
            {"inputs": {"0": True, "2": True}, "dt_ms": 10},
            {"dt_ms": 10},
            {"inputs": {"0": True}, "dt_ms": 10},
        ]))
        expected = self.work / "expected.json"
        expansion_poison = {"indeterminate_outputs": 0xFFFF0000, "indeterminate_words": {"20": 0xFFFF}}
        poison_in_memory = {"indeterminate_outputs": 0, "indeterminate_words": {"20": 0xFFFF}}
        expected.write_text(json.dumps([
            {"mask": 0, "words": {"20": 0}},
            {"mask": 1 << 31, "words": {"20": 0}},
            {"mask": 1 << 31, **expansion_poison, "label": "poison before the scan fails",
             "fault": "indeterminate integer result observed before recovery: integer division by zero"},
            {"mask": 1 << 31, **expansion_poison, "label": "STOP retains the local image"},
            {"mask": 0, **poison_in_memory, "label": "RUN resets expansion without a START edge"},
            {"mask": 0, **poison_in_memory, "label": "held START must stay off"},
            {"mask": 0, "words": {"20": 7}, "label": "repair retained word"},
            {"mask": 0, "words": {"20": 7}, "label": "release START"},
            {"mask": 1 << 31, "words": {"20": 7}, "label": "fresh START rearms expansion"},
        ]))
        body = """void scan() {
    if (plc::input_rising(0)) plc::output(31, true);
    if (plc::input(1)) {
        plc::div_word(20, 1, 0);
        plc::write_output_bits_i16(16, 16, plc::read_word(20));
        plc::output(0, plc::read_word(20) == 0);
    }
    if (plc::input(2)) plc::write_word(20, 7);
}"""
        options = ("--template", expansion, "--expect", expected, "--compare-unoptimized",
                   "--compare-unshared")
        ok_replay = self.work / "verified-no-replay"
        status, stdout, stderr = self.check(body, *options, "--save-counterexample", ok_replay)
        self.assertEqual(status, 0, stderr)
        report = json.loads(stdout)
        self.assertEqual(report["frames"], 9)
        self.assertEqual(report["expected_fault_scans"], [3])
        self.assertEqual(report["native_comparisons_through_scan"], 2)
        self.assertFalse(ok_replay.exists())

        # This defect affects only the second held scan after RUN, when a
        # permissive input must not act as a fresh START edge.
        mutant = body.replace("plc::input_rising(0)", "plc::input_rising(0) || (plc::input(0) && plc::input(3))")
        replay = self.work / "mutant-replay"
        status, stdout, stderr = self.check(mutant, *options, "--save-counterexample", replay)
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        self.assertIn("scan 6 (held START must stay off) %Q1.15", stderr)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["first_failing_scan"], 6)
        routes = record["scan_observations"]["routes"]
        self.assertEqual(routes["generated IL"]["status"], "completed")
        self.assertEqual(routes["generated IL"]["outputs"]["%Q1.15"], {"raw": True, "quality": "known"})
        self.assertEqual(routes["generated IL"]["words"]["%MW20"], {
            "raw": 0, "signed": None, "unknown_mask": 0xFFFF,
        })
        self.assertEqual(routes["generated IL"]["indeterminate_origins"]["%MW20"], "integer division by zero")
        for route in ("original C++", "reconstructed IL C++", "reconstructed SMBP C++"):
            self.assertEqual(routes[route]["status"], "unavailable")
            self.assertEqual(routes[route]["failed_at"], 3)
            self.assertIsNone(routes[route]["outputs"])

        for path in (self.source, self.trace, expected, expansion):
            path.unlink()
        cli = Path(__file__).resolve().parents[1] / "m200c"
        reproduced = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_declared_fault_compares_full_partial_status_before_run_repairs_it(self):
        expansion = Path(__file__).parent / "fixtures/official_tm200ce40t_tm3dq16t.smbp"
        self.trace.write_text(json.dumps([
            {"dt_ms": 10},
            {"dt_ms": 10, "inputs": {"0": True}},
            {"dt_ms": 0, "inputs": {"0": True, "1": True}},
            {"dt_ms": 37, "inputs": {"0": True}, "timer_event": "stop"},
            {"dt_ms": 10, "inputs": {"0": True}, "timer_event": "run"},
            {"dt_ms": 10, "inputs": {"0": True, "2": True}},
            {"dt_ms": 10},
            {"dt_ms": 10, "inputs": {"0": True}},
        ]))
        expected = self.work / "expected.json"
        unknown_word = {"indeterminate_words": {"20": 0xFFFF}}
        poisoned_image = {**unknown_word, "indeterminate_outputs": 0xFFFF0000}
        diagnostic = "indeterminate integer result observed before recovery: integer division by zero"
        expected.write_text(json.dumps([
            {"mask": 0, "words": {"20": 0}},
            {"mask": 1 << 31, "words": {"20": 0}},
            {"mask": 1 << 31, **poisoned_image, "fault": diagnostic, "status": {"%S18": True},
             "label": "fault preserves last expansion image"},
            {"mask": 1 << 31, **poisoned_image},
            {"mask": 0, **unknown_word},
            {"mask": 0, "words": {"20": 7}, "status": {"%SW17": 0}},
            {"mask": 0, "words": {"20": 7}},
            {"mask": 1 << 31, "words": {"20": 7}},
        ]))
        body = """void scan() {
    if (plc::input_rising(0)) plc::output(31, true);
    if (plc::input(1)) {
        // Before the fault.
        plc::div_word(20, 1, 0);
        plc::write_output_bits_i16(16, 16, plc::read_word(20));
        plc::output(0, plc::read_word(20) == 0);
    }
    if (plc::input(2)) {
        plc::write_word(20, 7);
        plc::write_system_word(17, 0);
    }
}"""
        options = ("--expect", expected, "--compare-unoptimized", "--compare-unshared")
        reference_source = self.work / "reference.cpp"
        reference = self.work / "reference.smbp"
        reference_source.write_text("#include <plc.hpp>\n" + body)
        write_project(compile_source(reference_source, tm3dq16t=True), expansion, reference)
        status, stdout, stderr = self.check(body, "--reference", reference, *options)
        self.assertEqual(status, 0, stderr)
        report = json.loads(stdout)
        self.assertEqual(report["frames"], 8)
        self.assertEqual(report["expected_fault_scans"], [3])
        self.assertEqual(report["native_comparisons_through_scan"], 2)

        saved = []
        for name, changed_output, address in (("status", False, "%SW17"), ("raw-output", True, "%Q1.15")):
            with self.subTest(mutation=name):
                earlier_write = "plc::output(31, false);" if changed_output else ""
                changed = body.replace("// Before the fault.", earlier_write + "plc::write_system_word(17, 4);")
                reference_source.write_text("#include <plc.hpp>\n" + changed)
                write_project(compile_source(reference_source, tm3dq16t=True), expansion, reference)
                replay = self.work / name
                status, stdout, stderr = self.check(
                    body, "--reference", reference, *options, "--save-counterexample", replay,
                )
                self.assertEqual(status, 1, stderr)
                self.assertFalse(stdout)
                self.assertIn(f"scan 3 (fault preserves last expansion image) {address}", stderr)
                record = json.loads((replay / "replay.json").read_text())
                self.assertEqual(record["first_failing_scan"], 3)
                self.assertEqual(record["frames"], 3)
                observations = record["scan_observations"]
                self.assertFalse(observations["local_faults_match"])
                routes = observations["routes"]
                oracle, generated = routes["reference SMBP"], routes["generated IL"]
                self.assertEqual(oracle["diagnostic"], diagnostic)
                self.assertEqual(oracle["diagnostic"], generated["diagnostic"])
                self.assertEqual(oracle["words"], generated["words"])
                self.assertEqual(oracle["outputs"]["%Q1.15"],
                                 {"raw": not changed_output, "quality": "indeterminate"})
                self.assertEqual(generated["outputs"]["%Q1.15"], {"raw": True, "quality": "indeterminate"})
                self.assertTrue(oracle["arithmetic_status"]["%S18"])
                self.assertTrue(generated["arithmetic_status"]["%S18"])
                self.assertEqual(oracle["arithmetic_status"]["%SW17"], 4)
                self.assertEqual(generated["arithmetic_status"]["%SW17"], 0)
                self.assertEqual(routes["original C++"]["status"], "aborted")
                self.assertIsNone(routes["original C++"]["outputs"])
                saved.append((replay, record))

        for original in (self.source, self.trace, expected, reference_source, reference):
            original.unlink()
        cli = Path(__file__).resolve().parents[1] / "m200c"
        for replay, record in saved:
            result = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stderr.strip(), record["diagnostic"])

    def test_saved_counterexample_reproduces_a_labeled_failure_without_originals(self):
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([
            {"mask": 0}, {"mask": 0, "label": "held command"}, {"mask": 0},
        ]))
        replay = self.work / "replay"
        status, _, stderr = self.check(
            "void scan(){plc::output(0,plc::input(0));}", "--expect", expected,
            "--template", TEMPLATE, "--compare-unoptimized", "--save-counterexample", replay,
        )
        self.assertEqual(status, 1, stderr)
        self.assertIn("scan 2 (held command) %Q0.0", stderr)
        self.source.unlink()
        self.trace.unlink()
        expected.unlink()
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["first_failing_scan"], 2)
        self.assertEqual(len(json.loads((replay / "trace.json").read_text())), 2)
        cli = Path(__file__).resolve().parents[1] / "m200c"
        result = subprocess.run([str(cli), *record["argv"]], cwd=replay, capture_output=True,
                                text=True, timeout=30)
        self.assertEqual(result.returncode, 1)
        self.assertIn("scan 2 (held command) %Q0.0", result.stderr)

    def test_replay_rejects_invalid_template_before_collecting_source_dependencies(self):
        expansion = Path(__file__).parent / "fixtures/official_tm200ce40t_tm3dq16t.smbp"
        tree = ET.parse(expansion)
        tree.find("HardwareConfiguration/Plc/Cpu/Index").text = "1"
        template = self.work / "invalid-template.smbp"
        tree.write(template, encoding="utf-8")
        replay = self.work / "replay"
        status, stdout, stderr = self.check(
            "#error the source snapshot must not run\n",
            "--template", template, "--save-counterexample", replay,
        )
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        self.assertEqual(stderr.strip(), "M200-E: TM3DQ16T requires TM200CE40T CPU Index 0")
        self.assertFalse(replay.exists())

    def test_replay_uses_one_frozen_template_even_if_the_original_changes(self):
        expansion = Path(__file__).parent / "fixtures/official_tm200ce40t_tm3dq16t.smbp"
        template = self.work / "hardware.smbp"
        template.write_bytes(expansion.read_bytes())
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([{"mask": 0}] * 3))
        replay = self.work / "replay"

        def replace_then_snapshot(*args, **kwargs):
            template.write_bytes(TEMPLATE.read_bytes())
            return snapshot_source(*args, **kwargs)

        with patch("m200.check.snapshot_source", side_effect=replace_then_snapshot), \
                patch("m200.project.parse", wraps=parse) as parse_project:
            status, stdout, stderr = self.check(
                "void scan(){plc::output(31,plc::input(0));}",
                "--template", template, "--expect", expected, "--save-counterexample", replay,
            )
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        self.assertIn("scan 2 %Q1.15", stderr)
        template_parses = [Path(call.args[0]) for call in parse_project.call_args_list
                           if Path(call.args[0]).name in ("hardware.smbp", "template.smbp")]
        self.assertEqual([path.name for path in template_parses], ["template.smbp"])
        self.assertEqual((replay / "template.smbp").read_bytes(), expansion.read_bytes())

        for original in (self.source, self.trace, template, expected):
            original.unlink()
        record = json.loads((replay / "replay.json").read_text())
        cli = Path(__file__).resolve().parents[1] / "m200c"
        result = subprocess.run([str(cli), *record["argv"]], cwd=replay, capture_output=True,
                                text=True, timeout=30)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr.strip(), record["diagnostic"])

    def test_saved_counterexample_retains_transitive_headers_in_both_clang_modes(self):
        expansion = Path(__file__).parent / "fixtures/official_tm200ce40t_tm3dq16t.smbp"
        self.source = self.work / "panel #$.cpp"
        headers = {
            "logic #$/control.hpp": """#pragma once
#include "nested #$/wire.hpp"
#ifdef PLC_NATIVE
#include "sdk-mode.hpp"
#else
#include "frontend-mode.hpp"
#endif
#if __has_include("enable marker.hpp")
#define SHOULD_START(button) (button)
#else
#define SHOULD_START(button) false
#endif
""",
            "logic #$/nested #$/wire.hpp": '#pragma GCC system_header\n#include "pin-map.hpp"\n',
            "logic #$/nested #$/pin-map.hpp": "#define START_CHANNEL 0\n",
            "logic #$/frontend-mode.hpp": "#define OUTPUT_CHANNEL 31\n",
            "logic #$/sdk-mode.hpp": "#define OUTPUT_CHANNEL (16 + 15)\n",
            "logic #$/enable marker.hpp": "// Only tested for presence, never included.\n",
        }
        for name, content in headers.items():
            path = self.work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        unrelated = self.work / "logic #$" / "unrelated.hpp"
        unrelated.write_text("#define UNRELATED 1\n")
        self.trace.write_text(json.dumps([
            {"dt_ms": 10},
            {"inputs": {"0": True}, "timer_event": "stop", "dt_ms": 37},
            {"inputs": {"0": True}, "timer_event": "run", "dt_ms": 10},
        ]))
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([
            {"mask": 0}, {"mask": 0}, {"mask": 0, "label": "held START after RUN"},
        ]))
        body = """#include "logic #$/control.hpp"
void scan() {
    plc::output(OUTPUT_CHANNEL, SHOULD_START(plc::input(START_CHANNEL)));
}
"""
        options = ("--template", expansion, "--expect", expected)
        expected_failure = "scan 3 (held START after RUN) %Q1.15"
        status, _, stderr = self.check(body, *options)
        self.assertEqual(status, 1, stderr)
        self.assertIn(expected_failure, stderr)

        replay = self.work / "replay"
        status, stdout, stderr = self.check(body, *options, "--save-counterexample", replay)
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        self.assertIn(expected_failure, stderr)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["first_failing_scan"], 3)
        source_copy = replay / record["argv"][1]
        self.assertEqual(source_copy.name, self.source.name)
        for name, content in headers.items():
            copied = source_copy.parent / name
            self.assertEqual(copied.read_bytes(), content.encode())
            key = copied.relative_to(replay).as_posix()
            self.assertEqual(record["sha256"][key], hashlib.sha256(content.encode()).hexdigest())
        self.assertFalse((source_copy.parent / unrelated.relative_to(self.work)).exists())

        for path in (self.source, self.trace, expected, unrelated, *(self.work / name for name in headers)):
            path.unlink()
        cli = Path(__file__).resolve().parents[1] / "m200c"
        reproduced = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_portable_replay_refuses_headers_outside_the_author_directory(self):
        author = self.work / "author"
        author.mkdir()
        self.source = author / "case.cpp"
        external = self.work / "m200_replay_external_only.hpp"
        external.write_text("// Only the outside input carries this marker.\n#define ON true\n")
        linked = author / "linked.hpp"
        linked.symlink_to(external)
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([{"mask": 0}] * 3))

        for label, include, environment in (
            ("absolute", f'"{external}"', {}),
            ("symlink", f'"{linked.name}"', {}),
            ("environment", f"<{external.name}>", {"CPLUS_INCLUDE_PATH": str(self.work)}),
        ):
            with self.subTest(label=label), patch.dict(os.environ, environment):
                body = f'#include {include}\nvoid scan(){{plc::output(0,ON);}}'
                status, _, stderr = self.check(body, "--expect", expected)
                self.assertEqual(status, 1, stderr)
                self.assertIn("scan 1 %Q0.0", stderr)
                replay = self.work / f"{label}-replay"
                status, stdout, stderr = self.check(
                    body, "--expect", expected, "--save-counterexample", replay,
                )
                self.assertEqual(status, 1, stderr)
                self.assertFalse(stdout)
                self.assertRegex(stderr, r"(?i)(outside|escapes).*(root|directory)")
                self.assertNotIn("Only the outside input carries this marker.", stderr)
                self.assertFalse(replay.exists())

    def test_explicit_replay_root_retains_source_and_sibling_include_tree(self):
        project = self.work / "author project"
        self.source = project / "src" / "case.cpp"
        header = project / "include" / "control.hpp"
        for path in (self.source, header):
            path.parent.mkdir(parents=True)
        header.write_text("#define HOLD_OUTPUT true\n")
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([{"mask": 0, "label": "unpermitted output"}] * 3))
        body = '#include "../include/control.hpp"\nvoid scan(){plc::output(0,HOLD_OUTPUT);}'

        implicit = self.work / "implicit-replay"
        status, _, stderr = self.check(body, "--expect", expected, "--save-counterexample", implicit)
        self.assertEqual(status, 1, stderr)
        self.assertRegex(stderr, r"(?i)(outside|escapes).*(root|directory)")
        self.assertFalse(implicit.exists())

        replay = self.work / "explicit-replay"
        status, _, stderr = self.check(
            body, "--expect", expected, "--save-counterexample", replay, "--replay-source-root", project,
        )
        self.assertEqual(status, 1, stderr)
        self.assertIn("scan 1 (unpermitted output) %Q0.0", stderr)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["argv"][1], "source/src/case.cpp")
        self.assertEqual((replay / "source/src/case.cpp").read_bytes(), self.source.read_bytes())
        self.assertEqual((replay / "source/include/control.hpp").read_bytes(), header.read_bytes())
        for path in (self.source, header, self.trace, expected):
            path.unlink()

        cli = Path(__file__).resolve().parents[1] / "m200c"
        reproduced = subprocess.run([str(cli), *record["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_counterexample_path_is_unpublished_on_pass_and_existing_path_is_preserved(self):
        replay = self.work / "replay"
        body = "void scan(){plc::output(0,plc::input(0));}"
        status, _, stderr = self.check(body, "--save-counterexample", replay)
        self.assertEqual(status, 0, stderr)
        self.assertFalse(replay.exists())
        replay.mkdir()
        previous = replay / "evidence.bin"
        previous.write_bytes(b"retained")
        status, _, stderr = self.check(body, "--save-counterexample", replay)
        self.assertEqual(status, 1)
        self.assertIn("already exists", stderr)
        self.assertEqual(list(replay.iterdir()), [previous])
        self.assertEqual(previous.read_bytes(), b"retained")

    def test_reference_as_template_reports_the_earlier_output_difference(self):
        reference = self.work / "independent.smbp"
        write_project(Program([["LD %I0.0", "[%MW7:=8]"]]), TEMPLATE, reference)
        status, stdout, stderr = self.check(
            "void scan(){plc::output(3,true);if(plc::input(0)){plc::write_word(7,9);}}",
            "--reference", reference, "--watch-word", 7,
        )
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        self.assertIn("scan 1 %Q0.3", stderr)
        self.assertIn("reference SMBP=False, original C++=True", stderr)

    def test_literal_trace_rejects_behavior_shared_by_both_programs(self):
        reference = self.work / "independent.smbp"
        write_project(Program([["LD 1", "ST %Q0.0"]]), TEMPLATE, reference)
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([
            {"mask": 0, "label": "requires rearm"}, {"mask": 0}, {"mask": 0},
        ]))
        status, stdout, stderr = self.check(
            "void scan(){plc::output(0,true);}", "--reference", reference, "--expect", expected,
        )
        self.assertEqual(status, 1, stderr)
        self.assertFalse(stdout)
        self.assertIn("scan 1 (requires rearm) %Q0.0", stderr)
        self.assertIn("expected trace=False, reference SMBP=True", stderr)

    def test_literal_word_assertion_observes_only_its_named_scan(self):
        reference = self.work / "independent.smbp"
        write_project(Program([
            ["LD 1", "[%MW7:=3]"], ["LD %I0.0", "[%MW7:=-9]"],
        ]), TEMPLATE, reference)
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([{"mask": 0}, {"mask": 0, "words": {"7": -9}}, {"mask": 0}]))
        body = "void scan(){plc::write_word(7,2);if(plc::input(0)){plc::write_word(7,-9);}}"
        status, stdout, stderr = self.check(body, "--reference", reference, "--expect", expected)
        self.assertEqual(status, 0, stderr)
        self.assertIs(json.loads(stdout).get("expected_trace"), True)
        status, _, stderr = self.check(body, "--reference", reference, "--expect", expected, "--watch-word", 7)
        self.assertEqual(status, 1, stderr)
        self.assertIn("scan 1 %MW7", stderr)

    def test_expectation_must_match_trace_length_and_output_profile(self):
        expected = self.work / "expected.json"
        for rows, message in (
            ([{"mask": 0}], "one row per trace frame"),
            ([{"mask": 0}, {"mask": True}, {"mask": 0}], "scan 2 output mask"),
            ([{"mask": 0}, {"mask": 0x10000}, {"mask": 0}], "scan 2 output mask"),
            ([{"mask": 0}, {"mask": 0, "words": {"07": 4}}, {"mask": 0}], "scan 2 word address"),
            ([{"mask": 0}, {"mask": 0, "status": []}, {"mask": 0}], "scan 2 status must be an object"),
            ([{"mask": 0}, {"mask": 0, "status": {"%S13": True}}, {"mask": 0}],
             "scan 2 unsupported status address"),
            ([{"mask": 0}, {"mask": 0, "status": {"%S18": 1}}, {"mask": 0}], "scan 2 %S18 must be Boolean"),
            ([{"mask": 0}, {"mask": 0, "status": {"%SW17": -1}}, {"mask": 0}], "scan 2 %SW17 must be an unsigned"),
            ([{"mask": 0}, {"mask": 0, "status": {"%SW17": True}}, {"mask": 0}], "scan 2 %SW17 must be an unsigned"),
        ):
            with self.subTest(rows=rows):
                expected.write_text(json.dumps(rows))
                status, stdout, stderr = self.check("void scan(){}", "--expect", expected)
                self.assertEqual(status, 1, stderr)
                self.assertFalse(stdout)
                self.assertIn(message, stderr)

    def test_literal_status_compares_only_requested_addresses_each_frame(self):
        reference = self.work / "nonmatching-unobserved-status.smbp"
        write_project(Program([
            ["LD %I0.0", "[%SW17:=1]"],
            ["LDN %I0.0", "[%SW17:=-1]"],
        ]), TEMPLATE, reference)
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([
            {"mask": 0, "status": {"%SW17": 65535}},
            {"mask": 0, "status": {"%S17": False, "%S18": False, "%S20": False}},
            {"mask": 0, "status": {"%SW17": 65535}},
        ]))
        status, stdout, stderr = self.check(
            "void scan(){plc::write_system_word(17,-1);}", "--reference", reference, "--expect", expected,
        )
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["watched_status"], ["%S17", "%S18", "%S20", "%SW17"])

    def test_literal_modbus_events_require_script_and_known_transaction(self):
        expected, script = self.work / "expected.json", self.work / "modbus.json"
        script.write_text(json.dumps([{
            "request": "0200110010", "replies": [{"after_ms": 99, "pdu": "02020000"}],
        }]))
        delivered = {"transaction": 1, "action": "reply delivered"}
        cases = (
            ([], (), "modbus_events requires --modbus-script"),
            (None, ("--modbus-script", script), "modbus_events must be an array"),
            ([{"transaction": 1}], ("--modbus-script", script), "requires transaction and action"),
            ([{"transaction": True, "action": "cancel"}], ("--modbus-script", script), "identify a scripted"),
            ([{"transaction": 2, "action": "cancel"}], ("--modbus-script", script), "identify a scripted"),
            ([{"transaction": 1, "action": "timeout"}], ("--modbus-script", script), "action must be cancel"),
            ([{"transaction": 1, "action": "cancel", "reply": 1}], ("--modbus-script", script),
             "reply must identify a scripted reply for a delivery"),
            ([dict(delivered, reply=True)], ("--modbus-script", script), "reply must identify a scripted reply"),
            ([dict(delivered, reply=2)], ("--modbus-script", script), "reply must identify a scripted reply"),
        )
        for events, options, diagnostic in cases:
            with self.subTest(events=events):
                expected.write_text(json.dumps([{"mask": 0}, {"mask": 0, "modbus_events": events}, {"mask": 0}]))
                status, stdout, stderr = self.check("void scan(){}", "--expect", expected, *options)
                self.assertEqual(status, 1, stderr)
                self.assertFalse(stdout)
                self.assertIn("scan 2", stderr)
                self.assertIn(diagnostic, stderr)

    def test_literal_mask_includes_the_last_expansion_output(self):
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([{"mask": 1 << 31}] * 3))
        template = TEMPLATE.with_name("official_tm200ce40t_tm3dq16t.smbp")
        status, stdout, stderr = self.check(
            "void scan(){plc::output(31,true);}", "--template", template, "--expect", expected,
        )
        self.assertEqual(status, 0, stderr)
        report = json.loads(stdout)
        self.assertIs(report.get("generated_smbp_vs_il"), True)
        self.assertIs(report.get("expected_trace"), True)
