"""Check FC06 echoes against the launched value and the TM3 process image."""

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
CASE = "tm3_write_echo"


class Tm3WriteEchoTests(unittest.TestCase):
    def test_echo_for_staged_value_is_invalid_for_the_inflight_write(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-write-echo-", dir=output) as directory:
            folder = Path(directory)
            template = write_template(folder / "template.smbp")
            source = Path(copyfile(FIXTURE / f"{CASE}.cpp", folder / "writer.cpp"))
            trace, expected, script = (
                Path(copyfile(FIXTURE / f"{CASE}_{name}.json", folder / f"{name}.json"))
                for name in ("trace", "expected", "modbus")
            )
            command = [
                CLI, "check", source, "--template", template, "--trace", trace,
                "--expect", expected, "--modbus-script", script,
                "--compare-unoptimized", "--compare-unshared",
            ]

            checked = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            report = json.loads(checked.stdout)
            self.assertEqual(report["frames"], 17)
            self.assertEqual(report["modbus_replay"], {"transactions": 3, "ignored_replies": 1})
            for check in ("original_cpp_vs_il", "reverse_cpp_vs_il", "generated_smbp_vs_il",
                          "expected_trace", "frontend_optimization_comparison"):
                self.assertTrue(report[check], check)
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            # Keep the function, address and due time, but echo the launched value.
            plans = json.loads(script.read_text())
            reply = plans[1]["replies"][0]
            self.assertEqual(reply, {"after_ms": 99, "pdu": "0600114005"})
            reply["pdu"] = "060011c002"
            script.write_text(json.dumps(plans))

            replay = folder / "replay"
            failed = subprocess.run([*command, "--save-counterexample", replay],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 10 (wrong-echo-matches-staging-at-99ms) %Q0.1", failed.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 10)
            self.assertEqual(record["frames"], 17)
            routes = record["scan_observations"]["routes"]
            for name in ("original C++", "generated SMBP"):
                with self.subTest(route=name):
                    observed = routes[name]
                    for pin in ("%Q0.1", "%Q0.3", "%Q1.1", "%Q1.14", "%Q1.15"):
                        self.assertTrue(observed["outputs"][pin]["raw"], pin)
                    for pin in ("%Q0.0", "%Q0.4", "%Q1.0"):
                        self.assertFalse(observed["outputs"][pin]["raw"], pin)
                    for address, value in (("%MW100", 16389), ("%MW101", 0), ("%MW102", 0),
                                           ("%MW103", 0), ("%MW104", -16382)):
                        self.assertEqual(observed["words"][address]["signed"], value, address)
                    self.assertEqual(observed["modbus_start_scans"], [2, 7])
                    self.assertEqual(observed["modbus_transport_events"],
                                     [{"transaction": 2, "action": "reply delivered"}])
                    self.assertEqual(observed["modbus_reply_origins"],
                                     [{"transaction": 2, "source_transaction": 2, "reply": 1}])
                    self.assertEqual(observed["modbus_discards"], [])

            for original in (source, template, trace, expected, script):
                original.unlink()
            repeated = subprocess.run([CLI, *record["argv"]], cwd=replay, capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), record["diagnostic"])
