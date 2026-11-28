"""Observe the READ-to-WRITE handoff on one serial line at its deadline."""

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
CASE = "tm3_serial_handoff"


class Tm3SerialHandoffTests(unittest.TestCase):
    def test_read_timeout_releases_the_line_before_the_same_scan_write(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-serial-handoff-", dir=output) as directory:
            folder = Path(directory)
            template = write_template(folder / "template.smbp")
            source = Path(copyfile(FIXTURE / f"{CASE}.cpp", folder / "handoff.cpp"))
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
            self.assertEqual(report["frames"], 13)
            self.assertEqual(report["modbus_replay"], {"transactions": 3, "ignored_replies": 2})
            for check in ("original_cpp_vs_il", "reverse_cpp_vs_il", "generated_smbp_vs_il",
                          "expected_trace", "frontend_optimization_comparison"):
                self.assertTrue(report[check], check)
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            # Polling the new owner first makes it see the old owner still busy.
            mutant = folder / "write-before-read.cpp"
            code = source.read_text()
            read = "    reader.update(plc::input(0), false);\n"
            write = "    writer.update(plc::input(1), false);\n"
            self.assertEqual(code.count(read + write), 1)
            mutant.write_text(code.replace(read + write, write + read))

            replay = folder / "replay"
            failed = subprocess.run([CLI, "check", mutant, *options, "--save-counterexample", replay],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 8 (read-timeout-allows-write-in-same-scan) %Q0.4", failed.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 8)
            self.assertEqual(record["frames"], 13)
            routes = record["scan_observations"]["routes"]
            for name in ("original C++", "generated SMBP"):
                with self.subTest(route=name):
                    observed = routes[name]
                    for pin in ("%Q0.3", "%Q0.6"):
                        self.assertTrue(observed["outputs"][pin]["raw"], pin)
                    for pin in ("%Q0.0", "%Q0.4", "%Q1.0", "%Q1.15"):
                        self.assertFalse(observed["outputs"][pin]["raw"], pin)
                    for address, value in (("%MW100", -32767), ("%MW101", 1), ("%MW110", 16387),
                                           ("%MW111", 255), ("%MW112", 11), ("%MW113", 0)):
                        self.assertEqual(observed["words"][address]["signed"], value, address)
                    self.assertEqual(observed["modbus_start_scans"], [2, 5])
                    self.assertEqual(observed["modbus_transport_events"],
                                     [{"transaction": 2, "action": "cancel"}])
                    self.assertNotIn("modbus_reply_origins", observed)
                    self.assertEqual(observed["modbus_discards"],
                                     [{"transaction": 2, "reply": 1, "reason": "canceled-ready"}])

            for original in (source, mutant, template, trace, expected, script):
                original.unlink()
            repeated = subprocess.run([CLI, *record["argv"]], cwd=replay, capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), record["diagnostic"])
