"""Replay Modbus scan faults without sockets, devices or a wall clock."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.compiler_reliability.modbus_replay.campaign import (
    deadline_campaign,
    identical_reply_rearm_campaign,
    lifecycle_campaign,
    power_campaign,
)
from examples.compiler_reliability.modbus_replay.make_tm3_retry_template import write_template as tm3_master_template
from examples.compiler_reliability.modbus_replay.tm3_interruption import build as build_tm3_interruption
from examples.compiler_reliability.modbus_replay.tm3_interruption import permutations as tm3_interruption_cases
from examples.compiler_reliability.modbus_replay.tm3_interruption import write_case as write_tm3_interruption_case
from m200.check import check_source
from m200.frontend import compile_source
from m200.il import Machine, validate_frames
from m200.modbus import CommunicationEngine, ModbusConfig, ModbusTransportError
from m200.modbus_replay import ModbusReplay, native_header, parse_script, read_script
from m200.model import CompileError, Program, ScanFailure
from m200.numeric import Number
from m200.project import write_project
from m200.scalar_numeric import Indeterminate


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/compiler_reliability/modbus_replay"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_modbus_bare_abort_read.smbp"


class ModbusReplayTests(unittest.TestCase):
    def test_duplicate_from_retired_token_cannot_finish_a_new_exchange(self):
        request = bytes.fromhex("0300110001")
        transport = ModbusReplay(parse_script([
            {"request": request.hex(), "replies": [
                {"after_ms": 20, "pdu": "03020044"},
                {"after_ms": 50, "pdu": "03020044"},
            ]},
            {"request": request.hex(), "replies": [{"after_ms": 40, "pdu": "03020045"}]},
        ]))
        config = ModbusConfig(first_obj=17)
        first = transport.start(config, request, 0)
        self.assertIsNone(transport.poll(first, 19))
        self.assertEqual(transport.poll(first, 20), bytes.fromhex("03020044"))
        second = transport.start(config, request, 25)
        self.assertIsNone(transport.poll(second, 50))
        self.assertEqual(transport.ignored_replies, 1)
        self.assertEqual(transport.poll(second, 65), bytes.fromhex("03020045"))
        transport.verify_finished()

    def test_rejects_invalid_replay_entries_and_requests(self):
        for script in (
            [{"request": "0300110001", "replies": [{"after_ms": True, "pdu": "03020044"}]}],
            [{"request": "0300110001", "replies": [{"after_ms": True, "kind": "broadcast"}]}],
            [{"request": "0300110001", "replies": [{"after_ms": 5, "kind": "response"}]}],
            [{"request": "0300110001", "replies": [
                {"after_ms": 5, "kind": "error", "comm_error": 256, "oper_error": 6},
            ]}],
            [{"request": "0300110001", "replies": [
                {"after_ms": 5, "kind": "error", "comm_error": 255, "oper_error": 1 << 31},
            ]}],
            [{"request": "0300110001", "replies": [
                {"after_ms": 5, "kind": "error", "comm_error": True, "oper_error": 6},
            ]}],
            [{"request": "0300110001", "replies": [
                {"after_ms": 5, "kind": "broadcast", "pdu": "03020044"},
            ]}],
            [{"request": "03001", "replies": []}],
            [{"request": "0300110001", "reply": []}],
        ):
            with self.subTest(script=script), self.assertRaises(CompileError):
                parse_script(script)
        transport = ModbusReplay(parse_script([{"request": "0300110001", "replies": []}]))
        with self.assertRaisesRegex(CompileError, "expected 0300110001"):
            transport.start(ModbusConfig(), bytes.fromhex("0300000001"), 0)
        with self.assertRaisesRegex(CompileError, "started 0 of 1"):
            transport.verify_finished()

    def check_fixture(self, *, script=None):
        frames = validate_frames(json.loads((FIXTURE / "trace.json").read_text()))
        return check_source(FIXTURE / "poller.cpp", frames, template=TEMPLATE,
                            expect=FIXTURE / "expected.json", compare_unoptimized=True,
                            modbus_script=script or FIXTURE / "modbus.json")

    def test_replays_fault_and_recovery_contract_through_native_and_project(self):
        result = self.check_fixture()
        self.assertTrue(result["expected_trace"])
        self.assertTrue(result["generated_smbp_vs_il"])
        self.assertTrue(result["frontend_optimization_comparison"])
        self.assertEqual(result["modbus_replay"], {"transactions": 5, "ignored_replies": 3})

    def test_missing_reference_request_retains_portable_after_trace_replay(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-terminal-replay-", dir=output) as directory:
            folder = Path(directory)
            source = folder / "poller.cpp"
            source.write_text("""#include <plc.hpp>
plc::ReadVar reader{0, plc::Link::Serial1, 1, 1, plc::Object::DiscreteInputs, 17, 16, 100};
void scan() { reader.update(plc::input(0), false); }
""")
            reference = folder / "silent.smbp"
            write_project(Program([["LD 0", "ST %Q0.0"]]), TEMPLATE, reference)
            trace = folder / "trace.json"
            trace.write_text(json.dumps([{}, {"inputs": {"0": True}}, {"inputs": {"0": True}}]))
            script = folder / "modbus.json"
            script.write_text(json.dumps([{"request": "0200110010", "replies": []}]))
            replay = folder / "replay"
            command = [str(ROOT / "m200c"), "check", str(source), "--reference", str(reference),
                       "--trace", str(trace), "--modbus-script", str(script),
                       "--save-counterexample", str(replay)]
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("started 0 of 1 scripted transactions", result.stderr)
            self.assertIn("counterexample saved to", result.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["frames"], 3)
            self.assertEqual(record["first_failing_scan"], 4)
            observations = record["scan_observations"]
            self.assertEqual(observations["phase"], "after_trace")
            self.assertEqual(observations["routes"]["reference SMBP"]["status"], "failed")
            self.assertEqual(observations["routes"]["generated IL"]["status"], "completed")
            self.assertEqual(observations["routes"]["original C++"]["status"], "completed")
            for path in (source, reference, trace, script):
                path.unlink()
            rerun = subprocess.run([str(ROOT / "m200c"), *record["argv"]], cwd=replay,
                                   capture_output=True, text=True, timeout=30)
            self.assertEqual(rerun.returncode, 1)
            self.assertEqual(rerun.stderr.strip(), record["diagnostic"])

    def test_after_trace_failure_keeps_native_and_local_missing_request_evidence(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-terminal-routes-", dir=output) as directory:
            folder = Path(directory)
            source = folder / "silent.cpp"
            source.write_text("#include <plc.hpp>\nvoid scan() {}\n")
            script = folder / "modbus.json"
            script.write_text(json.dumps([{"request": "0200110010", "replies": []}]))
            with self.assertRaises(ScanFailure) as raised:
                check_source(source, [{}, {}], modbus_script=script, compare_unoptimized=True)
        self.assertEqual(raised.exception.scan, 3)
        observations = raised.exception.observations
        self.assertEqual(observations["phase"], "after_trace")
        routes = observations["routes"]
        for route in ("original C++", "reconstructed IL C++"):
            self.assertEqual(routes[route]["status"], "aborted")
            self.assertIn("scripted request was never started", routes[route]["diagnostic"])
        for route in ("generated IL", "IL without frontend optimizations"):
            self.assertEqual(routes[route]["status"], "failed")
            self.assertIn("started 0 of 1 scripted transactions", routes[route]["diagnostic"])

    def test_destination_id_mismatch_is_replayable_with_identical_pdus_and_outputs(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-destination-replay-", dir=output) as directory:
            folder = Path(directory)
            source = folder / "poller.cpp"
            source.write_text("""#include <plc.hpp>
plc::ReadVar reader{0, plc::Link::Serial1, 1, 1, plc::Object::DiscreteInputs, 17, 16, 100};
void scan() { reader.update(plc::input(0), false); plc::output(0, reader.done()); }
""")
            reference = folder / "different-id.smbp"
            write_project(Program([
                ["LD %I0.1", "[%READ_VAR0.ID:=2]"],
                ["BLK %READ_VAR0", "LD %I0.0", "EXECUTE", "END_BLK"],
                ["LD %READ_VAR0.DONE", "ST %Q0.0"],
            ], communications={"%READ_VAR0": ModbusConfig(id=1, timeout_100ms=1,
                obj_type=1, first_obj=17, quantity=16, index_data=100)}), TEMPLATE, reference)
            trace = folder / "trace.json"
            execute = {"inputs": {"0": True}}
            trace.write_text(json.dumps([{}, execute, execute, {}, {"inputs": {"1": True}}, execute, execute]))
            script = folder / "modbus.json"
            script.write_text(json.dumps([
                {"request": "0200110010", "replies": [{"after_ms": 10, "pdu": pdu}]}
                for pdu in ("02023412", "02027856")
            ]))
            replay = folder / "replay"
            args = [str(ROOT / "m200c"), "check", str(source), "--reference", str(reference),
                    "--trace", str(trace), "--watch-word", "100", "--modbus-script", str(script),
                    "--save-counterexample", str(replay)]
            result = subprocess.run(args, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stdout or result.stderr)
            self.assertIn("scan 6 for transaction 2: reference SMBP=SL1/Id=2, original C++=SL1/Id=1",
                          result.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 6)
            self.assertEqual(record["frames"], 7)
            routes = record["scan_observations"]["routes"]
            self.assertEqual(routes["reference SMBP"]["modbus_targets"], [
                {"link": "SL1", "id": 1}, {"link": "SL1", "id": 2},
            ])
            self.assertEqual(routes["original C++"]["modbus_targets"], [{"link": "SL1", "id": 1}] * 2)
            for path in (source, reference, trace, script):
                path.unlink()
            reproduced = subprocess.run([str(ROOT / "m200c"), *record["argv"]], cwd=replay,
                                        capture_output=True, text=True, timeout=30)
            self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
            self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_native_source_catches_wrong_link_when_requests_start_on_different_scans(self):
        production = """#include <plc.hpp>
plc::ReadVar reader{0, plc::Link::Serial1, 1, 1, plc::Object::DiscreteInputs, 17, 16, 100};
void scan() { reader.update(plc::input(0), false); }
"""
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-wrong-link-", dir=output) as directory:
            folder = Path(directory)
            source, mutant = folder / "source.cpp", folder / "mutant.cpp"
            source.write_text(production)
            mutant.write_text(production.replace("Serial1", "Ethernet").replace("input(0)", "input(1)"))
            script = folder / "modbus.json"
            script.write_text(json.dumps([{"request": "0200110010", "replies": []}]))

            def compile_mutant(_source, **options):
                return compile_source(mutant, **options)

            with patch("m200.check.compile_source", compile_mutant):
                with self.assertRaises(ScanFailure) as raised:
                    frames = [{}, {"inputs": {"0": True}}, {"inputs": {"1": True}}]
                    check_source(source, frames, modbus_script=script)
        self.assertEqual(raised.exception.scan, 3)
        self.assertIn("original C++=SL1/Id=1, reconstructed IL C++=ETH1/Id=1", str(raised.exception))
        targets = raised.exception.observations["routes"]
        self.assertEqual(targets["generated IL"]["modbus_targets"], [{"link": "ETH1", "id": 1}])

    def test_request_timing_mismatch_with_identical_targets_pdus_outputs_and_clock(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-request-timing-", dir=output) as directory:
            folder = Path(directory)
            source = folder / "poller.cpp"
            source.write_text("""#include <plc.hpp>
plc::ReadVar reader{0, plc::Link::Serial1, 1, 1, plc::Object::DiscreteInputs, 17, 16, 100};
void scan() { reader.update(plc::input(0), false); }
""")
            reference = folder / "one-scan-later.smbp"
            write_project(Program(
                [["BLK %READ_VAR0", "LD %I0.1", "EXECUTE", "END_BLK"]],
                communications={"%READ_VAR0": ModbusConfig(id=1, timeout_100ms=1,
                    obj_type=1, first_obj=17, quantity=16, index_data=100)},
            ), TEMPLATE, reference)
            trace = folder / "trace.json"
            trace.write_text(json.dumps([
                {"dt_ms": 10},
                {"dt_ms": 0, "inputs": {"0": True}},
                {"dt_ms": 10, "inputs": {"1": True}},
                {"dt_ms": 0, "inputs": {"1": True}},
            ]))
            expected = folder / "expected.json"
            expected.write_text(json.dumps([
                {"mask": 0, "words": {"100": 0}},
                {"mask": 0, "words": {"100": 0}},
                {"mask": 0, "words": {"100": 0}, "label": "reference issues the request"},
                {"mask": 0, "words": {"100": 4660}},
            ]))
            script = folder / "modbus.json"
            script.write_text(json.dumps([{
                "request": "0200110010", "replies": [{"after_ms": 10, "pdu": "02023412"}],
            }]))
            replay = folder / "replay"
            command = [str(ROOT / "m200c"), "check", str(source), "--reference", str(reference),
                       "--trace", str(trace), "--expect", str(expected), "--modbus-script", str(script),
                       "--save-counterexample", str(replay)]
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stdout or result.stderr)
            self.assertIn("Modbus request timing mismatch at scan 3 (reference issues the request) "
                          "for transaction 1: reference SMBP started at scan 3, "
                          "original C++ started at scan 2", result.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 3)
            self.assertEqual(record["frames"], 4)
            routes = record["scan_observations"]["routes"]
            self.assertEqual(routes["reference SMBP"]["modbus_start_scans"], [3])
            self.assertEqual(routes["original C++"]["modbus_start_scans"], [2])
            self.assertEqual(routes["reference SMBP"]["modbus_targets"], routes["original C++"]["modbus_targets"])
            for path in (source, reference, trace, expected, script):
                path.unlink()
            reproduced = subprocess.run([str(ROOT / "m200c"), *record["argv"]], cwd=replay,
                                        capture_output=True, text=True, timeout=30)
            self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
            self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_compare_abort_and_reply_delivery_with_identical_sampled_outputs(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-terminal-effect-", dir=output) as directory:
            folder = Path(directory)
            source = folder / "poller.cpp"
            source.write_text("""#include <plc.hpp>
plc::ReadVar reader{0, plc::Link::Serial1, 1, 1, plc::Object::DiscreteInputs, 17, 16, 100};
void scan() { reader.update(plc::input(0), false); }
""")
            reference = folder / "aborting.smbp"
            write_project(Program(
                [
                    ["LD %I0.0", "ST %M0"], ["LD %I0.1", "ST %M1"],
                    ["BLK %READ_VAR0", "LD %M0", "EXECUTE", "LD %M1", "ABORT", "END_BLK"],
                ],
                communications={"%READ_VAR0": ModbusConfig(timeout_100ms=1, obj_type=1,
                    first_obj=17, quantity=16, index_data=100)},
            ), TEMPLATE, reference)
            trace = folder / "trace.json"
            trace.write_text(json.dumps([
                {"dt_ms": 10},
                {"dt_ms": 99, "inputs": {"0": True}},
                {"dt_ms": 1, "inputs": {"0": True, "1": True}},
                {"dt_ms": 0, "inputs": {"0": True}},
            ]))
            expected = folder / "expected.json"
            expectations = [{"mask": 0, "words": {"100": 0}} for _ in range(4)]
            expectations[2]["label"] = "abort at 99 ms with reply ready"
            expected.write_text(json.dumps(expectations))
            script = folder / "modbus.json"
            script.write_text(json.dumps([{
                "request": "0200110010",
                "replies": [{"after_ms": 99, "pdu": "02020000"}, {"after_ms": 100, "pdu": "02020000"}],
            }]))
            replay = folder / "replay"
            command = [str(ROOT / "m200c"), "check", str(source), "--reference", str(reference),
                       "--trace", str(trace), "--expect", str(expected), "--modbus-script", str(script),
                       "--save-counterexample", str(replay)]
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stdout or result.stderr)
            self.assertIn("Modbus transport mismatch at scan 3 (abort at 99 ms with reply ready) "
                          "for transaction 1: reference SMBP=cancel, original C++=reply delivered", result.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 3)
            self.assertEqual(record["frames"], 4)
            routes = record["scan_observations"]["routes"]
            self.assertEqual(routes["reference SMBP"]["modbus_transport_events"],
                             [{"transaction": 1, "action": "cancel"}])
            self.assertEqual(routes["original C++"]["modbus_transport_events"],
                             [{"transaction": 1, "action": "reply delivered"}])
            self.assertEqual(routes["generated IL"]["modbus_transport_events"],
                             routes["original C++"]["modbus_transport_events"])
            for path in (source, reference, trace, expected, script):
                path.unlink()
            reproduced = subprocess.run([str(ROOT / "m200c"), *record["argv"]], cwd=replay,
                                        capture_output=True, text=True, timeout=30)
            self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
            self.assertEqual(reproduced.stderr.strip(), record["diagnostic"])

    def test_cli_replays_same_token_on_two_adapters_at_modbus_deadline_boundaries(self):
        result = subprocess.run([
            str(ROOT / "m200c"), "check", str(FIXTURE / "adapter_poller.cpp"),
            "--trace", str(FIXTURE / "adapter_trace.json"),
            "--expect", str(FIXTURE / "adapter_expected.json"),
            "--modbus-script", str(FIXTURE / "adapter_modbus.json"),
            "--compare-unoptimized",
        ], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["frames"], 21)
        self.assertTrue(report["expected_trace"])
        self.assertTrue(report["frontend_optimization_comparison"])
        self.assertEqual(report["modbus_replay"], {"transactions": 5, "ignored_replies": 4})

    def test_literal_request_starts_catch_same_clock_permissive_and_target_faults(self):
        source = FIXTURE / "ordered_start.cpp"
        expected = FIXTURE / "ordered_start_expected.json"
        command = [
            str(ROOT / "m200c"), "check", str(source), "--template", str(TEMPLATE),
            "--trace", str(FIXTURE / "ordered_start_trace.json"),
            "--modbus-script", str(FIXTURE / "ordered_start_modbus.json"),
            "--compare-unoptimized", "--compare-unshared",
        ]
        result = subprocess.run([*command, "--expect", str(expected)], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["modbus_replay"], {"transactions": 2, "ignored_replies": 2})

        source_text = source.read_text()
        variants = (
            ("missing-permissive", source_text.replace(" && plc::input(1)", ""),
             7, "start-held-without-permissive", "expected trace=no request, original C++=SL1/Id=1"),
            ("wrong-retry-id", source_text.replace("    reader.update", """    if (plc::input(2)) {
        reader.set_property(plc::CommProperty::Id, 2);
    }
    reader.update"""),
             8, "permissive-restored-at-same-time", "expected trace=SL1/Id=1, original C++=SL1/Id=2"),
        )
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-literal-starts-", dir=output) as directory:
            folder = Path(directory)
            rows = json.loads(expected.read_text())
            for row in rows:
                del row["modbus_starts"]
            legacy = folder / "legacy.json"
            legacy.write_text(json.dumps(rows))
            for name, text, scan, label, diagnostic in variants:
                with self.subTest(name=name):
                    mutant = folder / (name + ".cpp")
                    mutant.write_text(text)
                    altered = [*command[:2], str(mutant), *command[3:]]
                    equivalent_sampled = subprocess.run([*altered, "--expect", str(legacy)],
                                                        capture_output=True, text=True, timeout=30)
                    self.assertEqual(equivalent_sampled.returncode, 0, equivalent_sampled.stderr)
                    replay = folder / name
                    failed = subprocess.run([*altered, "--expect", str(expected), "--save-counterexample", str(replay)],
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(failed.returncode, 1, failed.stderr)
                    self.assertIn(f"Modbus start contract mismatch at scan {scan} ({label})", failed.stderr)
                    self.assertIn(diagnostic, failed.stderr)
                    saved = json.loads((replay / "replay.json").read_text())
                    self.assertEqual(saved["first_failing_scan"], scan)
                    self.assertEqual(saved["frames"], 9)
                    routes = saved["scan_observations"]["routes"]
                    self.assertEqual(routes["original C++"]["modbus_start_scans"], [2, scan])
                    mutant.unlink()
                    rerun = subprocess.run([str(ROOT / "m200c"), *saved["argv"]], cwd=replay,
                                           capture_output=True, text=True, timeout=30)
                    self.assertEqual(rerun.returncode, 1, rerun.stderr)
                    self.assertEqual(rerun.stderr.strip(), saved["diagnostic"])

    def test_literal_request_start_schema_uses_existing_link_and_id_ranges(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-start-schema-", dir=output) as directory:
            folder = Path(directory)
            source = folder / "empty.cpp"
            expected = folder / "expected.json"
            script = folder / "modbus.json"
            trace = folder / "trace.json"
            source.write_text("#include <plc.hpp>\nvoid scan(){}\n")
            script.write_text("[]\n")
            trace.write_text("[{}]\n")
            command = [str(ROOT / "m200c"), "check", str(source), "--trace", str(trace), "--expect", str(expected)]
            with_script = ("--modbus-script", str(script))
            for starts, options, diagnostic in (
                ([], (), "modbus_starts requires --modbus-script"),
                ({}, with_script, "modbus_starts must be an array"),
                ([{"id": 3}], with_script, "requires link and id"),
                ([{"link": "SL2", "id": 1}], with_script, "link must be SL1 or ETH1"),
                ([{"link": "SL1", "id": True}], with_script, "id must be in 0..247"),
                ([{"link": "SL1", "id": 248}], with_script, "id must be in 0..247"),
                ([{"link": "ETH1", "id": 0}], with_script, "id must be in 1..16"),
                ([{"link": "ETH1", "id": 17}], with_script, "id must be in 1..16"),
            ):
                with self.subTest(starts=starts):
                    expected.write_text(json.dumps([{"mask": 0, "modbus_starts": starts}]))
                    result = subprocess.run([*command, *options], capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(diagnostic, result.stderr)

            expected.write_text(json.dumps([{"mask": 0, "modbus_starts": []}]))
            result = subprocess.run([*command, *with_script], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_stop_cancels_independent_links_with_colliding_tokens_on_one_scan(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-stop-two-links-", dir=output) as directory:
            script = Path(directory) / "modbus.json"
            script.write_text(json.dumps({
                "rebind_at_ms": 20,
                "initial": [{"request": "0200110010", "replies": [{"after_ms": 15, "pdu": "02020000"}]}],
                "replacement": [{"request": "0200210010", "replies": [{"after_ms": 15, "pdu": "02020000"}]}],
            }))
            both = {"0": True, "1": True}
            frames = [
                {"dt_ms": 10},
                {"dt_ms": 10, "inputs": {"0": True}},
                {"dt_ms": 1, "inputs": both},
                {"dt_ms": 100, "inputs": both, "timer_event": "stop"},
                {"inputs": both, "timer_event": "run"},
            ]
            report = check_source(FIXTURE / "adapter_poller.cpp", frames, modbus_script=script,
                                  compare_unoptimized=True)
        self.assertEqual(report["modbus_replay"], {"transactions": 2, "ignored_replies": 2})

    def test_exported_serial_request_keeps_its_owner_when_adapter_changes_before_timeout(self):
        original = json.loads((FIXTURE / "modbus.json").read_text())
        script = {"rebind_at_ms": 189, "initial": original[:2], "replacement": original[2:]}
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-adapter-replay-", dir=output) as directory:
            path = Path(directory) / "modbus.json"
            path.write_text(json.dumps(script))
            report = self.check_fixture(script=path)
            self.assertEqual(report["frames"], 40)
            self.assertTrue(report["generated_smbp_vs_il"])
            self.assertTrue(report["expected_trace"])
            self.assertEqual(report["modbus_replay"], {"transactions": 5, "ignored_replies": 3})
            script["rebind_at_ms"] = True
            path.write_text(json.dumps(script))
            with self.assertRaisesRegex(CompileError, "rebind_at_ms must be a nonnegative integer"):
                read_script(path)

    def test_only_valid_reply_recovers_indeterminate_receive_words_after_retry(self):
        frames = validate_frames(json.loads((FIXTURE / "word_recovery_trace.json").read_text()))
        source = FIXTURE / "word_recovery.cpp"
        script = FIXTURE / "word_recovery_modbus.json"
        report = check_source(source, frames, template=TEMPLATE,
                              expect=FIXTURE / "word_recovery_expected.json",
                              modbus_script=script, compare_unoptimized=True)
        self.assertEqual(report["frames"], 13)
        self.assertEqual(report["modbus_replay"], {"transactions": 3, "ignored_replies": 2})

        replay = ModbusReplay(read_script(script).initial)
        vm = Machine(compile_source(source), communication_transport=replay)
        for scan, frame in enumerate(frames, 1):
            with self.subTest(scan=scan):
                replay.advance(vm.now)
                vm.step(frame["inputs"], frame["dt_ms"])
                destination = vm.read_number(Number("i16", "%MW100"))
                neighbor = vm.read_number(Number("i16", "%MW101"))
                self.assertIsInstance(neighbor, Indeterminate)
                if scan < 11:
                    self.assertIsInstance(destination, Indeterminate)
                else:
                    self.assertEqual(destination, 4660)

    def test_indeterminate_write_source_fails_before_transport_starts(self):
        template = ROOT / "tests/fixtures/official_tm200ce40t_modbus_bare_abort_write.smbp"
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-indeterminate-send-", dir=output) as directory:
            source, script = Path(directory) / "send.cpp", Path(directory) / "modbus.json"
            source.write_text('''#include <plc.hpp>
plc::WriteVar writer{0, plc::Link::Serial1, 1, 1, plc::Object::Coils, 17, 16, 100};
void scan() {
    if(plc::input(1)) { plc::div_word(100,1,0); }
    writer.update(plc::input(0),plc::input(2));
    plc::output(0,writer.busy());
}
''')
            script.write_text("[]\n")
            frames = [{"inputs": {"1": True}}, {"inputs": {"0": True}}]
            with self.assertRaises(ScanFailure) as raised:
                check_source(source, frames, template=template, modbus_script=script,
                             compare_unoptimized=True)
            self.assertEqual(raised.exception.scan, 2)
            snapshots = raised.exception.observations["routes"]
            for name in ("generated IL", "generated SMBP", "IL without frontend optimizations",
                         "SMBP without frontend optimizations"):
                self.assertIn("indeterminate integer result", snapshots[name]["diagnostic"])
                self.assertEqual(snapshots[name]["outputs"]["%Q0.0"], {"raw": False, "quality": "known"})

    def test_early_mutated_reply_breaks_the_deadline_contract(self):
        script = json.loads((FIXTURE / "modbus.json").read_text())
        script[1]["replies"][0]["after_ms"] = 99
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-replay-mutation-", dir=output) as directory:
            path = Path(directory) / "modbus.json"
            path.write_text(json.dumps(script))
            with self.assertRaisesRegex(CompileError, "one-ms-before-timeout.*%Q0.0"):
                self.check_fixture(script=path)
            replay = path.parent / "replay"
            command = [str(ROOT / "m200c"), "check", str(FIXTURE / "poller.cpp"),
                       "--template", str(TEMPLATE), "--trace", str(FIXTURE / "trace.json"),
                       "--expect", str(FIXTURE / "expected.json"), "--modbus-script", str(path),
                       "--compare-unoptimized", "--save-counterexample", str(replay)]
            original = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertEqual(original.returncode, 1, original.stderr)
            self.assertIn("one-ms-before-timeout", original.stderr)
            path.unlink()
            saved = json.loads((replay / "replay.json").read_text())
            self.assertGreater(saved["first_failing_scan"], 0)
            self.assertEqual(saved["frames"], 40)
            reproduced = subprocess.run([str(ROOT / "m200c"), *saved["argv"]], cwd=replay,
                                        capture_output=True, text=True, timeout=30)
            self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
            self.assertEqual(reproduced.stderr.strip(), saved["diagnostic"])

    def run_campaign(self, campaign, label, *, source_name="poller.cpp", mutation=None, failure=None):
        evidence = ROOT / "output/compiler-reliability/modbus-temporal"
        evidence.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=f"{label}-", dir=evidence) as directory:
            path = Path(directory)
            campaign.write(path)
            source = FIXTURE / source_name
            if mutation:
                before, after = mutation
                text = source.read_text()
                self.assertEqual(text.count(before), 1)
                source = path / source.name
                source.write_text(text.replace(before, after))
            # Unexpected failures must retain evidence after the temporary
            # campaign files have been removed. Deliberate mutants use a
            # temporary replay after checking that it is self-contained.
            replay = path / "replay" if failure else evidence / f"{path.name}-replay"
            command = [
                str(ROOT / "m200c"), "check", str(source), "--template", str(TEMPLATE),
                "--trace", str(path / "trace.json"), "--expect", str(path / "expected.json"),
                "--modbus-script", str(path / "modbus.json"), "--compare-unoptimized",
                "--save-counterexample", str(replay),
            ]
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            if not failure:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(replay.exists())
                return json.loads(result.stdout)

            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(failure, result.stderr)
            source.unlink()
            saved = json.loads((replay / "replay.json").read_text())
            reproduced = subprocess.run([str(ROOT / "m200c"), *saved["argv"]], cwd=replay,
                                        capture_output=True, text=True, timeout=30)
            self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
            self.assertEqual(reproduced.stderr.strip(), saved["diagnostic"])
            self.assertEqual(saved["frames"], len(campaign.frames))

    def test_deadline_campaign_uses_scan_time_not_transport_arrival_time(self):
        campaign = deadline_campaign()
        result = self.run_campaign(campaign, "deadline")
        self.assertEqual(result["frames"], len(campaign.frames))
        self.assertEqual(result["modbus_replay"], {"transactions": 10, "ignored_replies": 7})

    def test_stop_retires_pending_request_and_requires_deliberate_rearm(self):
        campaign = lifecycle_campaign()
        result = self.run_campaign(campaign, "lifecycle")
        self.assertEqual(result["frames"], len(campaign.frames))
        self.assertEqual(result["modbus_replay"], {"transactions": 3, "ignored_replies": 4})

    def test_reply_provenance_detects_identical_late_reply_delivered_to_rearmed_request(self):
        def misroute_stale_reply(script):
            code = native_header(script)
            delivery = "if (state.active && !state.ready) state.ready = &reply;"
            self.assertEqual(code.count(delivery), 1)
            return code.replace(delivery, """
                if (index == 0 && !state.active && states[1].active && !states[1].ready)
                    states[1].ready = &reply;
                else """ + delivery)

        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        for interruption in ("abort", "stop"):
            with self.subTest(interruption=interruption), TemporaryDirectory(
                prefix=f"modbus-rearm-{interruption}-", dir=output,
            ) as directory:
                folder = Path(directory)
                campaign = identical_reply_rearm_campaign(interruption)
                campaign.write(folder)
                check_options = {
                    "template": TEMPLATE, "expect": folder / "expected.json",
                    "modbus_script": folder / "modbus.json", "compare_unoptimized": True,
                }
                source = FIXTURE / "poller.cpp"
                report = check_source(source, campaign.frames, **check_options)
                self.assertEqual(report["modbus_replay"], {"transactions": 2, "ignored_replies": 3})
                with patch("m200.native.native_header", side_effect=misroute_stale_reply):
                    with self.assertRaisesRegex(
                        ScanFailure, "expected trace=transaction 2 reply 1, original C\\+\\+=transaction 1 reply 2",
                    ) as detected:
                        check_source(source, campaign.frames, **check_options)
                self.assertEqual(detected.exception.scan, len(campaign.frames) - 1)
                routes = detected.exception.observations["routes"]
                self.assertEqual(routes["original C++"]["modbus_transport_events"],
                                 routes["generated IL"]["modbus_transport_events"])
                self.assertEqual(
                    {address: cell["raw"] for address, cell in routes["original C++"]["outputs"].items()},
                    {address: cell["raw"] for address, cell in routes["generated IL"]["outputs"].items()},
                )
                self.assertEqual(routes["original C++"]["words"], routes["generated IL"]["words"])
                self.assertEqual(routes["original C++"]["modbus_reply_origins"],
                                 [{"transaction": 2, "source_transaction": 1, "reply": 2}])
                self.assertEqual(routes["generated IL"]["modbus_reply_origins"],
                                 [{"transaction": 2, "source_transaction": 2, "reply": 1}])
                # An older literal still compares provenance between the routes.
                del campaign.expected[-2]["modbus_events"][0]["reply"]
                campaign.write(folder)
                with patch("m200.native.native_header", side_effect=misroute_stale_reply):
                    with self.assertRaisesRegex(
                        ScanFailure, "original C\\+\\+=transaction 1 reply 2, generated IL=transaction 2 reply 1",
                    ):
                        check_source(source, campaign.frames, **check_options)

    def test_saved_reply_provenance_replay_catches_changed_order_of_identical_replies(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-reply-provenance-", dir=output) as directory:
            folder = Path(directory)
            campaign = identical_reply_rearm_campaign("stop")
            campaign.exchanges[1]["replies"].reverse()
            campaign.write(folder)
            source, replay = folder / "poller.cpp", folder / "replay"
            source.write_bytes((FIXTURE / "poller.cpp").read_bytes())
            command = [
                str(ROOT / "m200c"), "check", str(source), "--template", str(TEMPLATE),
                "--trace", str(folder / "trace.json"), "--expect", str(folder / "expected.json"),
                "--modbus-script", str(folder / "modbus.json"), "--compare-unoptimized",
                "--save-counterexample", str(replay),
            ]
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("Modbus reply provenance mismatch at scan 17 (stale-and-fresh-identical-replies) "
                          "for transaction 2: expected trace=transaction 2 reply 1, "
                          "original C++=transaction 2 reply 2", result.stderr)
            saved = json.loads((replay / "replay.json").read_text())
            self.assertEqual(saved["frames"], len(campaign.frames))
            self.assertEqual(saved["first_failing_scan"], len(campaign.frames) - 1)
            for filename in ("poller.cpp", "trace.json", "expected.json", "modbus.json"):
                (folder / filename).unlink()
            rerun = subprocess.run([str(ROOT / "m200c"), *saved["argv"]], cwd=replay,
                                   capture_output=True, text=True, timeout=30)
            self.assertEqual(rerun.returncode, 1, rerun.stderr)
            self.assertEqual(rerun.stderr.strip(), saved["diagnostic"])

    def test_broadcast_send_completion_replays_stop_retry_timeout_and_invalid_echo(self):
        template = ROOT / "tests/fixtures/official_tm200ce40t_modbus_bare_abort_write.smbp"
        command = [
            str(ROOT / "m200c"), "check", str(FIXTURE / "broadcast.cpp"), "--template", str(template),
            "--trace", str(FIXTURE / "broadcast_trace.json"), "--expect", str(FIXTURE / "broadcast_expected.json"),
            "--compare-unoptimized",
        ]
        script = FIXTURE / "broadcast_modbus.json"
        result = subprocess.run([*command, "--modbus-script", str(script)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["frames"], 17)
        self.assertTrue(report["generated_smbp_vs_il"])
        self.assertTrue(report["frontend_optimization_comparison"])
        self.assertEqual(report["modbus_replay"], {"transactions": 4, "ignored_replies": 3})

        mutant = json.loads(script.read_text())
        mutant[1]["replies"][0]["after_ms"] = 100
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-broadcast-deadline-", dir=output) as directory:
            folder = Path(directory)
            altered, replay = folder / "modbus.json", folder / "replay"
            altered.write_text(json.dumps(mutant))
            result = subprocess.run([*command, "--modbus-script", str(altered), "--save-counterexample", str(replay)],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("retry-completes-at-99ms) %Q0.0", result.stderr)
            saved = json.loads((replay / "replay.json").read_text())
            self.assertEqual(saved["first_failing_scan"], 9)
            self.assertEqual(saved["frames"], 17)
            altered.unlink()
            rerun = subprocess.run([str(ROOT / "m200c"), *saved["argv"]], cwd=replay,
                                   capture_output=True, text=True, timeout=30)
            self.assertEqual(rerun.returncode, 1, rerun.stderr)
            self.assertEqual(rerun.stderr.strip(), saved["diagnostic"])

    def test_transport_poll_error_timeout_abort_and_rearm(self):
        command = [
            str(ROOT / "m200c"), "check", str(FIXTURE / "transport_error.cpp"), "--template", str(TEMPLATE),
            "--trace", str(FIXTURE / "transport_error_trace.json"),
            "--expect", str(FIXTURE / "transport_error_expected.json"),
            "--compare-unoptimized", "--compare-unshared",
        ]
        script = FIXTURE / "transport_error_modbus.json"
        result = subprocess.run([*command, "--modbus-script", str(script)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["frames"], 16)
        self.assertEqual(report["modbus_replay"], {"transactions": 4, "ignored_replies": 4})
        self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

        earlier = json.loads(script.read_text())
        earlier[1]["replies"][0]["after_ms"] = 99
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-error-deadline-", dir=output) as directory:
            folder = Path(directory)
            altered, replay = folder / "early-error.json", folder / "replay"
            altered.write_text(json.dumps(earlier))
            first = subprocess.run([*command, "--modbus-script", str(altered), "--save-counterexample", str(replay)],
                                   capture_output=True, text=True, timeout=30)
            self.assertEqual(first.returncode, 1, first.stderr)
            self.assertIn("at scan 7 (second-pending-at-99ms) %Q0.1", first.stderr)
            saved = json.loads((replay / "replay.json").read_text())
            self.assertEqual(saved["first_failing_scan"], 7)
            self.assertEqual(saved["frames"], 16)
            altered.unlink()
            repeated = subprocess.run([str(ROOT / "m200c"), *saved["argv"]], cwd=replay,
                                      capture_output=True, text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), saved["diagnostic"])

    def test_literal_poll_error_is_distinct_from_wire_exception_with_equal_status(self):
        command = [
            str(ROOT / "m200c"), "check", str(FIXTURE / "transport_error.cpp"), "--template", str(TEMPLATE),
            "--trace", str(FIXTURE / "transport_error_trace.json"),
        ]
        plans = json.loads((FIXTURE / "transport_error_modbus.json").read_text())
        rows = json.loads((FIXTURE / "transport_error_expected.json").read_text())
        # A valid wire exception and the scripted transport error can expose
        # identical FB status codes, receive words and digital outputs.
        plans[0]["replies"][0].update(comm_error=254, oper_error=2)
        rows[3]["words"].update({"101": 254, "102": 2})
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-error-or-response-", dir=output) as directory:
            folder = Path(directory)
            expect, script = folder / "expected.json", folder / "modbus.json"
            expect.write_text(json.dumps(rows))
            script.write_text(json.dumps(plans))
            args = [*command, "--expect", str(expect), "--modbus-script", str(script)]
            baseline = subprocess.run(args, capture_output=True, text=True, timeout=30)
            self.assertEqual(baseline.returncode, 0, baseline.stderr)
            plans[0]["replies"][0] = {"after_ms": 99, "pdu": "8202"}
            script.write_text(json.dumps(plans))
            callback = rows[3].pop("modbus_events")
            expect.write_text(json.dumps(rows))
            same_image = subprocess.run(args, capture_output=True, text=True, timeout=30)
            self.assertEqual(same_image.returncode, 0, same_image.stderr)
            rows[3]["modbus_events"] = callback
            expect.write_text(json.dumps(rows))
            replay = folder / "replay"
            mismatch = subprocess.run([*args, "--save-counterexample", str(replay)], capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(mismatch.returncode, 1, mismatch.stderr)
            self.assertIn("Modbus transport mismatch at scan 4 (poll-error-at-99ms)", mismatch.stderr)
            self.assertIn("expected trace=transport error delivered, cancel, original C++=reply delivered, cancel",
                          mismatch.stderr)
            saved = json.loads((replay / "replay.json").read_text())
            self.assertEqual(saved["first_failing_scan"], 4)
            self.assertEqual(saved["frames"], 16)
            script.unlink()
            expect.unlink()
            repeated = subprocess.run([str(ROOT / "m200c"), *saved["argv"]], cwd=replay,
                                      capture_output=True, text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), saved["diagnostic"])

    def test_tm3_timeout_and_fresh_reply_commit_at_stale_collision(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        work = TemporaryDirectory(prefix="modbus-tm3-retry-", dir=output)
        self.addCleanup(work.cleanup)
        folder = Path(work.name)
        template = tm3_master_template(folder / "template.smbp")
        command = [
            str(ROOT / "m200c"), "check", str(FIXTURE / "tm3_retry.cpp"), "--template", str(template),
            "--trace", str(FIXTURE / "tm3_retry_trace.json"), "--expect", str(FIXTURE / "tm3_retry_expected.json"),
            "--compare-unoptimized", "--compare-unshared",
        ]
        script = FIXTURE / "tm3_retry_modbus.json"
        healthy = subprocess.run([*command, "--modbus-script", str(script)],
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(healthy.returncode, 0, healthy.stderr)
        report = json.loads(healthy.stdout)
        self.assertEqual(report["frames"], 17)
        self.assertEqual(report["modbus_replay"], {"transactions": 3, "ignored_replies": 2})
        self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

        plans = json.loads(script.read_text())
        duplicate = plans[1]["replies"].pop()
        duplicate["after_ms"] = 99
        plans[2]["replies"].insert(0, duplicate)
        wrong_script, replay = folder / "stale-for-fresh.json", folder / "replay"
        wrong_script.write_text(json.dumps(plans))
        failed = subprocess.run([*command, "--modbus-script", str(wrong_script), "--save-counterexample", str(replay)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn("scan 16 (only-fresh-response-commits-expansion) %Q1.1", failed.stderr)
        saved = json.loads((replay / "replay.json").read_text())
        self.assertEqual(saved["first_failing_scan"], 16)
        self.assertEqual(saved["frames"], 17)
        routes = saved["scan_observations"]["routes"]
        self.assertTrue(routes["original C++"]["outputs"]["%Q0.0"]["raw"])
        self.assertEqual(routes["original C++"]["modbus_reply_origins"],
                         [{"transaction": 3, "source_transaction": 3, "reply": 1}])
        self.assertEqual(routes["generated SMBP"]["words"]["%MW100"]["signed"], 4660)
        wrong_script.unlink()
        template.unlink()
        reproduced = subprocess.run([str(ROOT / "m200c"), *saved["argv"]], cwd=replay,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
        self.assertEqual(reproduced.stderr.strip(), saved["diagnostic"])

    def test_tm3_declared_fault_at_timeout_preserves_replay_of_the_later_response(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="modbus-tm3-declared-fault-", dir=output) as directory:
            folder = Path(directory)
            template = tm3_master_template(folder / "template.smbp")
            source, trace, expected = (folder / name for name in ("fault.cpp", "trace.json", "expected.json"))
            body = (FIXTURE / "tm3_retry.cpp").read_text()
            source.write_text(body[:body.rindex("}")] + """
    if (plc::input(2)) {
        plc::write_word(20, 0);
        plc::div_word(21, 1, plc::read_word(20));
        plc::output(5, plc::read_word(21) == 0);
    }
}
""")
            frames = json.loads((FIXTURE / "tm3_retry_trace.json").read_text())
            frames[9]["inputs"]["2"] = True
            trace.write_text(json.dumps(frames))
            rows = json.loads((FIXTURE / "tm3_retry_expected.json").read_text())
            rows[9].update({
                "fault": "indeterminate integer result observed before recovery: integer division by zero",
                "indeterminate_words": {"21": 65535}, "status": {"%S18": True},
                "modbus_discards": [{"transaction": 2, "reply": 1, "reason": "canceled-ready"}],
            })
            rows[15]["modbus_discards"] = [{"transaction": 2, "reply": 2, "reason": "retired"}]
            expected.write_text(json.dumps(rows))
            script = FIXTURE / "tm3_retry_modbus.json"
            command = [str(ROOT / "m200c"), "check", str(source), "--template", str(template),
                       "--trace", str(trace), "--expect", str(expected), "--compare-unoptimized", "--compare-unshared"]
            healthy = subprocess.run([*command, "--modbus-script", str(script)],
                                     capture_output=True, text=True, timeout=30)
            self.assertEqual(healthy.returncode, 0, healthy.stderr)
            report = json.loads(healthy.stdout)
            self.assertEqual(report["expected_fault_scans"], [10])
            self.assertEqual(report["native_comparisons_through_scan"], 9)
            self.assertEqual(report["modbus_replay"], {"transactions": 3, "ignored_replies": 2})

            plans = json.loads(script.read_text())
            stale = dict(plans[1]["replies"][-1], after_ms=99)
            plans[2]["replies"].insert(0, stale)
            altered, replay = folder / "stale-for-fresh.json", folder / "counterexample"
            altered.write_text(json.dumps(plans))
            failed = subprocess.run([*command, "--modbus-script", str(altered), "--save-counterexample", str(replay)],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 16 (only-fresh-response-commits-expansion) %Q1.1", failed.stderr)
            saved = json.loads((replay / "replay.json").read_text())
            self.assertEqual(saved["first_failing_scan"], 16)
            self.assertEqual(saved["frames"], 17)
            self.assertEqual(saved["scan_observations"]["expected_fault_scans"], [10])
            self.assertEqual(saved["scan_observations"]["routes"]["original C++"]["failed_at"], 10)
            for original in (source, template, trace, expected, altered):
                original.unlink()
            reproduced = subprocess.run([str(ROOT / "m200c"), *saved["argv"]], cwd=replay,
                                        capture_output=True, text=True, timeout=30)
            self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
            self.assertEqual(reproduced.stderr.strip(), saved["diagnostic"])

    def test_stop_discards_poll_errors_on_the_declared_scans_and_saves_shifted_duplicate(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-modbus-discard-replay-", dir=output) as directory:
            folder = Path(directory)
            template = tm3_master_template(folder / "template.smbp")
            source, trace, expected, script = (
                folder / name for name in ("poller.cpp", "trace.json", "expected.json", "modbus.json")
            )
            source.write_bytes((FIXTURE / "tm3_retry.cpp").read_bytes())
            frames, rows, exchanges = build_tm3_interruption([(100, 0, 0, False)])
            exchanges[1]["replies"] = [
                {"after_ms": age, "kind": "error", "comm_error": 255, "oper_error": 6}
                for age in (100, 107, 100)
            ]
            for row in rows:
                row["modbus_discards"] = []
            rows[7]["modbus_discards"] = [
                {"transaction": 2, "reply": 3, "reason": "duplicate"},
                {"transaction": 2, "reply": 1, "reason": "canceled-ready"},
            ]
            rows[12]["modbus_discards"] = [{"transaction": 2, "reply": 2, "reason": "retired"}]
            trace.write_text(json.dumps(frames))
            expected.write_text(json.dumps(rows))
            script.write_text(json.dumps(exchanges))
            command = [
                str(ROOT / "m200c"), "check", str(source), "--template", str(template),
                "--trace", str(trace), "--expect", str(expected), "--modbus-script", str(script),
                "--compare-unoptimized", "--compare-unshared",
            ]
            baseline = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertEqual(baseline.returncode, 0, baseline.stderr)
            report = json.loads(baseline.stdout)
            self.assertTrue(report["original_cpp_vs_il"])
            self.assertTrue(report["reverse_cpp_vs_il"])
            self.assertTrue(report["generated_smbp_vs_il"])
            self.assertEqual(report["modbus_replay"], {"transactions": 3, "ignored_replies": 3})

            def omit_native_retired_outcomes(replay_script):
                code = native_header(replay_script)
                discard = "else record_discard(reply, state.active ? 'D' : 'R');"
                self.assertEqual(code.count(discard), 1)
                return code.replace(discard, "else if (state.active) record_discard(reply, 'D');")

            with patch("m200.native.native_header", side_effect=omit_native_retired_outcomes):
                with self.assertRaisesRegex(
                    ScanFailure, r"Modbus discard mismatch at scan 13 for transaction 2 reply 2: "
                    r"original C\+\+=no discard, generated IL=retired",
                ) as differential:
                    check_source(source, frames, template=template, modbus_script=script)
            routes = differential.exception.observations["routes"]
            self.assertEqual(routes["original C++"]["modbus_discards"], [])
            self.assertEqual(routes["generated IL"]["modbus_discards"], rows[12]["modbus_discards"])

            # Slide a retired poll error onto the fresh reply's scan. The
            # request, output and transport callback traces stay identical.
            exchanges[1]["replies"][1]["after_ms"] = 127
            script.write_text(json.dumps(exchanges))
            replay = folder / "counterexample"
            failed = subprocess.run([*command, "--save-counterexample", str(replay)],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("Modbus discard mismatch at scan 13 (STOP at 100 ms, reply +0, dwell 0 / "
                          "retired duplicate while qualifying) for transaction 2 reply 2: "
                          "expected trace=retired, original C++=no discard", failed.stderr)
            saved = json.loads((replay / "replay.json").read_text())
            self.assertEqual(saved["first_failing_scan"], 13)
            self.assertEqual(saved["frames"], 15)
            routes = saved["scan_observations"]["routes"]
            self.assertEqual(len(routes), 9)
            for route in routes.values():
                self.assertEqual(route["modbus_discards"], [])
            for original in (source, template, trace, expected, script):
                original.unlink()
            reproduced = subprocess.run([str(ROOT / "m200c"), *saved["argv"]], cwd=replay,
                                        capture_output=True, text=True, timeout=30)
            self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
            self.assertEqual(reproduced.stderr.strip(), saved["diagnostic"])

    def test_tm3_abort_stop_matrix_blocks_retained_data_on_run(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-abort-stop-matrix-", dir=output) as directory:
            folder = Path(directory)
            template = tm3_master_template(folder / "template.smbp")
            cli = str(ROOT / "m200c")
            common = ["--template", str(template), "--compare-unoptimized", "--compare-unshared"]
            source = FIXTURE / "tm3_retry.cpp"
            sweep = folder / "matrix"
            cases = list(tm3_interruption_cases())
            self.assertEqual(len(cases), 36)
            write_tm3_interruption_case(sweep, cases)
            result = subprocess.run([
                cli, "check", str(source), *common, "--trace", str(sweep / "trace.json"),
                "--expect", str(sweep / "expected.json"), "--modbus-script", str(sweep / "modbus.json"),
            ], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["frames"], 558)
            self.assertEqual(report["modbus_replay"], {"transactions": 108, "ignored_replies": 72})
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            mutant = folder / "stale-output-after-run.cpp"
            text = source.read_text()
            self.assertEqual(text.count("else if (reader.done())"), 1)
            mutant.write_text(text.replace(
                "else if (reader.done())", "else if (reader.done() || (plc::system(13) && eligible))",
            ))
            command = [cli, "check", str(mutant), *common]
            legacy = subprocess.run([
                *command, "--trace", str(FIXTURE / "tm3_retry_trace.json"),
                "--expect", str(FIXTURE / "tm3_retry_expected.json"),
                "--modbus-script", str(FIXTURE / "tm3_retry_modbus.json"),
            ], capture_output=True, text=True, timeout=30)
            self.assertEqual(legacy.returncode, 0, legacy.stderr)

            case = folder / "stop-at-deadline"
            write_tm3_interruption_case(case, [(100, 0, 0, False)])
            replay = folder / "replay"
            failed = subprocess.run([
                *command, "--trace", str(case / "trace.json"), "--expect", str(case / "expected.json"),
                "--modbus-script", str(case / "modbus.json"), "--save-counterexample", str(replay),
            ], capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("first RUN must keep expansion clear) %Q1.0", failed.stderr)
            saved = json.loads((replay / "replay.json").read_text())
            self.assertEqual(saved["first_failing_scan"], 9)
            self.assertEqual(saved["frames"], 15)
            observed = saved["scan_observations"]["routes"]["original C++"]
            self.assertFalse(observed["outputs"]["%Q0.0"]["raw"])
            self.assertFalse(observed["outputs"]["%Q0.15"]["raw"])
            self.assertTrue(observed["outputs"]["%Q1.0"]["raw"])
            self.assertEqual(observed["words"]["%MW100"]["signed"], -32767)
            self.assertEqual(observed["modbus_transport_events"], [])
            mutant.unlink()
            for name in ("trace.json", "expected.json", "modbus.json"):
                (case / name).unlink()
            reproduced = subprocess.run([cli, *saved["argv"]], cwd=replay,
                                        capture_output=True, text=True, timeout=30)
            self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
            self.assertEqual(reproduced.stderr.strip(), saved["diagnostic"])

    def test_power_return_retires_pending_reply_and_checks_parameter_retention(self):
        for restart in ("warm_restart", "cold_restart"):
            with self.subTest(restart=restart):
                campaign = power_campaign(restart)
                result = self.run_campaign(campaign, restart, source_name="power_poller.cpp")
                self.assertEqual(result["frames"], len(campaign.frames))
                self.assertEqual(result["modbus_replay"], {"transactions": 3, "ignored_replies": 2})

    def test_stop_retires_every_token_even_if_transport_cancellation_fails(self):
        canceled = []
        busy_during_cancel = []

        class FailingCancel(ModbusReplay):
            def cancel(self, token):
                canceled.append(token)
                busy_during_cancel.append(engine.status("serial").busy or engine.status("ethernet").busy)
                if token == 1:
                    raise ModbusTransportError("adapter could not cancel token")
                super().cancel(token)

        transport = FailingCancel(parse_script([{"request": "0300000001", "replies": []}] * 3))
        words = [0, 0]
        engine = CommunicationEngine(transport)
        configs = {
            "serial": ModbusConfig(index_data=0),
            "ethernet": ModbusConfig(link="ETH1", index_data=1),
        }
        for key, config in configs.items():
            engine.update(key, config, False, False, 0, words)
        for key, config in configs.items():
            self.assertTrue(engine.update(key, config, True, False, 1, words).busy)
        with self.assertRaisesRegex(ModbusTransportError, "could not cancel token"):
            engine.lifecycle("stop")
        self.assertEqual(canceled, [1, 2])
        self.assertEqual(busy_during_cancel, [False, False])
        for key, config in configs.items():
            self.assertFalse(engine.status(key).busy)
            self.assertFalse(engine.update(key, config, True, False, 2, words).busy)
        engine.update("serial", configs["serial"], False, False, 3, words)
        self.assertTrue(engine.update("serial", configs["serial"], True, False, 4, words).busy)
        self.assertEqual(words, [0, 0])

    def test_pending_exchange_keeps_its_original_transport_with_colliding_tokens(self):
        def adapter(reply, delay):
            return ModbusReplay(parse_script([{
                "request": "0300000001",
                "replies": [{"after_ms": delay, "pdu": reply}],
            }]))

        old = adapter("03020011", 99)
        new = adapter("03020022", 1)
        engine = CommunicationEngine(old)
        words = [0, 0]
        serial = ModbusConfig(index_data=0)
        ethernet = ModbusConfig(link="ETH1", index_data=1)
        engine.update("serial", serial, False, False, 0, words)
        engine.update("ethernet", ethernet, False, False, 0, words)
        self.assertTrue(engine.update("serial", serial, True, False, 0, words).busy)
        engine.transport = new
        self.assertTrue(engine.update("ethernet", ethernet, True, False, 10, words).busy)

        # Both active requests own the numeric token 1. The earlier response
        # on the replacement must never complete the original serial request.
        serial_state = engine.update("serial", serial, True, False, 11, words)
        self.assertEqual(words, [0, 0])
        self.assertTrue(serial_state.busy)
        self.assertTrue(engine.update("ethernet", ethernet, True, False, 11, words).done)
        self.assertEqual(words, [0, 34])
        self.assertTrue(engine.update("serial", serial, True, False, 99, words).done)
        self.assertEqual(words, [17, 34])
        old.verify_finished()
        new.verify_finished()

    def test_cancellation_uses_each_starting_transport_exactly_once(self):
        for event in ("timeout", "abort", "stop", "power_off", "cold"):
            with self.subTest(event=event):
                canceled = []

                class Adapter:
                    def __init__(self, name):
                        self.name = name

                    def start(self, config, request, now_ms):
                        return 1

                    def poll(self, token, now_ms):
                        raise AssertionError("a terminal event should precede polling")

                    def cancel(self, token):
                        canceled.append((self.name, token))

                old, new = Adapter("old"), Adapter("new")
                engine = CommunicationEngine(old)
                serial = ModbusConfig(timeout_100ms=1, index_data=0)
                ethernet = ModbusConfig(link="ETH1", index_data=1)
                words = [0, 0]
                engine.update("serial", serial, False, False, 0, words)
                engine.update("ethernet", ethernet, False, False, 0, words)
                engine.update("serial", serial, True, False, 0, words)
                engine.transport = new
                engine.update("ethernet", ethernet, True, False, 99, words)

                if event in ("timeout", "abort"):
                    state = engine.update("serial", serial, True, event == "abort", 100, words)
                    self.assertEqual(state.comm_error, 2 if event == "abort" else 1)
                    self.assertEqual(canceled, [("old", 1)])
                    self.assertTrue(engine.status("ethernet").busy)
                    engine.transport = None
                    engine.lifecycle("stop")
                else:
                    engine.transport = None
                    engine.lifecycle(event)
                engine.lifecycle("stop")
                self.assertEqual(canceled, [("old", 1), ("new", 1)])
                self.assertEqual(words, [0, 0])

    def test_native_stop_retires_both_links_before_notifying_the_transport(self):
        sdk_probe = r"""
#define PLC_NATIVE
#include <plc.hpp>
using namespace plc::detail;
plc::ReadVar serial{0, plc::Link::Serial1, 1, 1, plc::Object::HoldingWords, 0, 1, 100};
plc::ReadVar ethernet{1, plc::Link::Ethernet, 1, 1, plc::Object::HoldingWords, 0, 1, 101};
struct CancellationError {};
unsigned started = 0, canceled = 0;
bool remained_busy = false;
ModbusStartResult start(void*, const CommunicationConfig&, const unsigned char*, unsigned,
                        unsigned long long) { return {true, ++started}; }
ModbusPollResult poll(void*, ModbusToken, unsigned long long, unsigned char*, unsigned) { return {}; }
void cancel(void*, ModbusToken token) {
    ++canceled;
    remained_busy |= serial.busy() || ethernet.busy();
    if (token == 2) throw CancellationError{};
}
int main() {
    modbus_transport = {nullptr, start, poll, cancel};
    serial.update(false, false);
    ethernet.update(false, false);
    serial.update(true, false);
    ethernet.update(true, false);
    if (!serial.busy() || !ethernet.busy()) return 1;
    try {
        timer_event(TimerEvent::stop);
        return 2;
    } catch (const CancellationError&) {}
    if (remained_busy || canceled != 2 || serial.busy() || ethernet.busy()) return 3;
    serial.update(false, false);
    serial.update(true, false);
    if (started != 2) return 4;
    timer_event(TimerEvent::run);
    serial.update(true, false);
    if (serial.busy() || started != 2) return 5;
    serial.update(false, false);
    serial.update(true, false);
    return !serial.busy() || started != 3 ? 6 : 0;
}
"""
        output = ROOT / "output/compiler-reliability/modbus-temporal"
        output.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="native-stop-", dir=output) as work:
            source = Path(work) / "probe.cpp"
            binary = Path(work) / "probe"
            source.write_text(sdk_probe)
            compiled = subprocess.run([
                os.environ.get("M200_CLANG", "clang++"), "-std=c++17", "-I", str(ROOT / "sdk"),
                str(source), "-o", str(binary),
            ], capture_output=True, text=True, timeout=30)
            self.assertEqual(compiled.returncode, 0, compiled.stderr)
            result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_campaign_reproduces_missing_abort_and_held_start_mutations(self):
        campaign = lifecycle_campaign()
        cases = (
            (("reader.update(execute, interrupt);", "reader.update(execute, plc::input(2));"),
             "abort-wins-against-reply-and-timeout"),
            (("else if (fresh)", "else if (request)"), "abort-held-start-after-qualification-window"),
        )
        for mutation, label in cases:
            with self.subTest(mutation=mutation):
                self.run_campaign(campaign, "mutation", mutation=mutation, failure=label)
