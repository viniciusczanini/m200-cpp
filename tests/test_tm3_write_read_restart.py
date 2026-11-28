"""Keep an overlapping FC23 buffer intact until a fresh post-return reply."""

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
CASE = "tm3_write_read_restart"


class Tm3WriteReadRestartTests(unittest.TestCase):
    def test_retired_reply_cannot_change_the_next_write_after_power_return(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-write-read-restart-", dir=output) as directory:
            folder = Path(directory)
            template = write_template(folder / "template.smbp")
            source = Path(copyfile(FIXTURE / f"{CASE}.cpp", folder / "write-read.cpp"))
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
            self.assertEqual(report["frames"], 18)
            self.assertEqual(report["modbus_replay"], {"transactions": 4, "ignored_replies": 2})
            for check in ("original_cpp_vs_il", "reverse_cpp_vs_il", "generated_smbp_vs_il",
                          "expected_trace", "frontend_optimization_comparison"):
                self.assertTrue(report[check], check)
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            # Deliver a copy to the current token when the retired duplicate
            # arrives. The two requests started exactly 100 ms apart.
            plans = json.loads(script.read_text())
            retired, current = plans[1:3]
            self.assertEqual(retired["request"], current["request"])
            duplicate = retired["replies"][1]
            self.assertEqual(duplicate, {"after_ms": 102, "pdu": current["replies"][0]["pdu"]})
            current["replies"].insert(0, {**duplicate, "after_ms": 2})
            script.write_text(json.dumps(plans))

            replay = folder / "replay"
            failed = subprocess.run([*command, "--save-counterexample", replay],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 12 (retired-duplicate-cannot-commit-shared-word) %Q0.0", failed.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 12)
            self.assertEqual(record["frames"], 18)
            routes = record["scan_observations"]["routes"]
            for name in ("original C++", "generated SMBP"):
                with self.subTest(route=name):
                    observed = routes[name]
                    for pin in ("%Q0.0", "%Q0.1", "%Q0.4", "%Q1.0", "%Q1.1", "%Q1.14", "%Q1.15"):
                        self.assertTrue(observed["outputs"][pin]["raw"], pin)
                    self.assertFalse(observed["outputs"]["%Q0.3"]["raw"])
                    for address, value in (("%MW100", -16381), ("%MW101", 8738),
                                           ("%MW102", 4660), ("%MW103", 0)):
                        self.assertEqual(observed["words"][address]["signed"], value, address)
                    self.assertEqual(observed["modbus_start_scans"], [2, 5, 11])
                    self.assertEqual(observed["modbus_transport_events"],
                                     [{"transaction": 3, "action": "reply delivered"}])
                    self.assertEqual(observed["modbus_reply_origins"],
                                     [{"transaction": 3, "source_transaction": 3, "reply": 1}])
                    self.assertEqual(observed["modbus_discards"],
                                     [{"transaction": 2, "reply": 2, "reason": "retired"}])

            for original in (source, template, trace, expected, script):
                original.unlink()
            repeated = subprocess.run([CLI, *record["argv"]], cwd=replay, capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), record["diagnostic"])
