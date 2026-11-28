"""Distinguish a valid wire exception from a mismatched response at 99 ms."""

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
CASE = "tm3_exception"


class Tm3ExceptionTests(unittest.TestCase):
    def test_wrong_function_clears_the_last_confirmed_expansion_image(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-exception-", dir=output) as directory:
            folder = Path(directory)
            template = write_template(folder / "template.smbp")
            source = Path(copyfile(FIXTURE / f"{CASE}.cpp", folder / "poller.cpp"))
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
            self.assertEqual(report["frames"], 19)
            self.assertEqual(report["modbus_replay"], {"transactions": 4, "ignored_replies": 1})
            for check in ("original_cpp_vs_il", "reverse_cpp_vs_il", "generated_smbp_vs_il",
                          "expected_trace", "frontend_optimization_comparison"):
                self.assertTrue(report[check], check)
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            # Change only the function byte so the same exception code becomes valid.
            plans = json.loads(script.read_text())
            reply = plans[2]["replies"][0]
            self.assertEqual(reply, {"after_ms": 99, "pdu": "8306"})
            reply["pdu"] = "8206"
            script.write_text(json.dumps(plans))

            replay = folder / "replay"
            failed = subprocess.run([*command, "--save-counterexample", replay],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 11 (wrong-function-at-99ms-with-ack) %Q0.0", failed.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 11)
            self.assertEqual(record["frames"], 19)
            routes = record["scan_observations"]["routes"]
            for name in ("original C++", "generated SMBP"):
                with self.subTest(route=name):
                    observed = routes[name]
                    for pin in ("%Q0.0", "%Q0.1", "%Q0.4", "%Q0.5", "%Q1.0", "%Q1.15"):
                        self.assertTrue(observed["outputs"][pin]["raw"], pin)
                    self.assertFalse(observed["outputs"]["%Q0.6"]["raw"])
                    for address, value in (("%MW100", -32767), ("%MW101", 254),
                                           ("%MW102", 6), ("%MW103", 0)):
                        self.assertEqual(observed["words"][address]["signed"], value, address)
                    self.assertEqual(observed["modbus_start_scans"], [2, 5, 9])
                    self.assertEqual(observed["modbus_transport_events"], [
                        {"transaction": 3, "action": "reply delivered"},
                        {"transaction": 3, "action": "cancel"},
                    ])
                    self.assertEqual(observed["modbus_reply_origins"],
                                     [{"transaction": 3, "source_transaction": 3, "reply": 1}])
                    self.assertEqual(observed["modbus_discards"], [])

            for original in (source, template, trace, expected, script):
                original.unlink()
            repeated = subprocess.run([CLI, *record["argv"]], cwd=replay, capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), record["diagnostic"])
