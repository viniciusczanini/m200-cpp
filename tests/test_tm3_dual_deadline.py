"""Check independent Modbus deadlines on a single TM3 output scan."""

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
CASE = "tm3_dual_deadline"


class Tm3DualDeadlineTests(unittest.TestCase):
    def test_serial_timeout_inhibits_ethernet_success_on_the_same_scan(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-dual-deadline-", dir=output) as directory:
            folder = Path(directory)
            template = write_template(folder / "template.smbp", ethernet=True)
            trace, expected, script = (
                Path(copyfile(FIXTURE / f"{CASE}_{name}.json", folder / f"{name}.json"))
                for name in ("trace", "expected", "modbus")
            )
            source = Path(copyfile(FIXTURE / f"{CASE}.cpp", folder / "poller.cpp"))
            options = [
                "--template", template, "--trace", trace, "--expect", expected,
                "--modbus-script", script, "--compare-unoptimized", "--compare-unshared",
            ]

            healthy = subprocess.run([CLI, "check", source, *options], capture_output=True,
                                     text=True, timeout=30)
            self.assertEqual(healthy.returncode, 0, healthy.stderr)
            report = json.loads(healthy.stdout)
            self.assertEqual(report["frames"], 10)
            self.assertEqual(report["modbus_replay"], {"transactions": 3, "ignored_replies": 5})
            for check in ("original_cpp_vs_il", "reverse_cpp_vs_il", "generated_smbp_vs_il",
                          "expected_trace", "frontend_optimization_comparison"):
                self.assertTrue(report[check], check)
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            # Let a successful Ethernet read bypass the serial fault latch.
            mutant = folder / "ethernet-bypasses-inhibit.cpp"
            code = source.read_text()
            guard = "if (blocked)"
            self.assertEqual(code.count(guard), 1)
            mutant.write_text(code.replace(guard, "if (blocked && !ethernet.done())"))

            replay = folder / "replay"
            failed = subprocess.run([CLI, "check", mutant, *options, "--save-counterexample", replay],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 5 (serial-100ms-ethernet-99ms) %Q0.0", failed.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 5)
            self.assertEqual(record["frames"], 10)
            routes = record["scan_observations"]["routes"]
            for name in ("original C++", "generated SMBP"):
                with self.subTest(route=name):
                    observed = routes[name]
                    for pin in ("%Q0.0", "%Q0.3", "%Q0.5", "%Q0.6", "%Q1.0", "%Q1.14"):
                        self.assertTrue(observed["outputs"][pin]["raw"], pin)
                    self.assertFalse(observed["outputs"]["%Q1.15"]["raw"])
                    self.assertEqual(observed["words"]["%MW100"]["signed"], -32767)
                    self.assertEqual(observed["words"]["%MW101"]["signed"], 1)
                    self.assertEqual(observed["words"]["%MW110"]["signed"], 16385)
                    self.assertEqual(observed["modbus_start_scans"], [2, 3])
                    self.assertCountEqual(observed["modbus_transport_events"], [
                        {"transaction": 1, "action": "cancel"},
                        {"transaction": 2, "action": "reply delivered"},
                    ])
                    self.assertEqual(observed["modbus_reply_origins"],
                                     [{"transaction": 2, "source_transaction": 2, "reply": 1}])
                    self.assertEqual(observed["modbus_discards"],
                                     [{"transaction": 1, "reply": 1, "reason": "canceled-ready"}])

            for original in (source, mutant, template, trace, expected, script):
                original.unlink()
            repeated = subprocess.run([CLI, *record["argv"]], cwd=replay, capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), record["diagnostic"])
