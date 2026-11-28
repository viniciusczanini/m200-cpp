"""Replay an application watchdog abort while both Modbus links have replies."""

import json
from pathlib import Path
from shutil import copyfile
import subprocess
from tempfile import TemporaryDirectory
import unittest

from examples.compiler_reliability.modbus_replay.make_tm3_retry_template import write_template


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/compiler_reliability/modbus_replay"
CLI = str(ROOT / "m200c")
CASE = "tm3_heartbeat_abort"


class Tm3HeartbeatAbortTests(unittest.TestCase):
    def test_expired_ethernet_heartbeat_aborts_only_the_serial_payload(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-heartbeat-abort-", dir=output) as directory:
            folder = Path(directory)
            template = write_template(folder / "template.smbp", ethernet=True)
            source = Path(copyfile(FIXTURE / f"{CASE}.cpp", folder / "heartbeat.cpp"))
            trace, expected, script = (
                Path(copyfile(FIXTURE / f"{CASE}_{name}.json", folder / f"{name}.json"))
                for name in ("trace", "expected", "modbus")
            )
            options = [
                "--template", template, "--trace", trace, "--expect", expected,
                "--modbus-script", script, "--compare-unoptimized", "--compare-unshared",
            ]

            checked = subprocess.run([CLI, "check", source, *options], capture_output=True,
                                     text=True, timeout=30)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            report = json.loads(checked.stdout)
            self.assertEqual(report["frames"], 20)
            self.assertEqual(report["modbus_replay"], {"transactions": 6, "ignored_replies": 2})
            for check in ("original_cpp_vs_il", "reverse_cpp_vs_il", "generated_smbp_vs_il",
                          "expected_trace", "frontend_optimization_comparison"):
                self.assertTrue(report[check], check)
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            # The application can still clear the image while losing the Abort.
            mutant = folder / "watchdog-without-abort.cpp"
            code = source.read_text()
            update = "payload.update(start_payload, expired);"
            self.assertEqual(code.count(update), 1)
            mutant.write_text(code.replace(update, "payload.update(start_payload, false);"))

            replay = folder / "replay"
            failed = subprocess.run([CLI, "check", mutant, *options, "--save-counterexample", replay],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 10 (watchdog-abort-at-40ms-with-both-replies-ready) %Q0.2", failed.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 10)
            self.assertEqual(record["frames"], 20)
            routes = record["scan_observations"]["routes"]
            for name in ("original C++", "generated SMBP"):
                with self.subTest(route=name):
                    observed = routes[name]
                    for pin in ("%Q0.1", "%Q0.3", "%Q0.4", "%Q0.5"):
                        self.assertTrue(observed["outputs"][pin]["raw"], pin)
                    for pin in ("%Q0.0", "%Q0.2", "%Q0.7", "%Q1.0", "%Q1.15"):
                        self.assertFalse(observed["outputs"][pin]["raw"], pin)
                    for address, value in (("%MW100", 2), ("%MW101", 0), ("%MW102", 4), ("%MW110", 8196)):
                        self.assertEqual(observed["words"][address]["signed"], value, address)
                    self.assertEqual(observed["modbus_start_scans"], [2, 4, 7, 8])
                    self.assertEqual(observed["modbus_transport_events"], [
                        {"transaction": 4, "action": "reply delivered"},
                        {"transaction": 3, "action": "reply delivered"},
                    ])
                    self.assertEqual(observed["modbus_reply_origins"], [
                        {"transaction": 4, "source_transaction": 4, "reply": 1},
                        {"transaction": 3, "source_transaction": 3, "reply": 1},
                    ])
                    self.assertEqual(observed["modbus_discards"], [])

            for original in (source, mutant, template, trace, expected, script):
                original.unlink()
            repeated = subprocess.run([CLI, *record["argv"]], cwd=replay, capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), record["diagnostic"])
