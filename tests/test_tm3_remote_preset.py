"""Restart a completed TON when a Modbus reply changes its preset."""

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
CASE = "tm3_remote_preset"


class Tm3RemotePresetTests(unittest.TestCase):
    def test_reply_at_old_deadline_cannot_publish_before_the_new_deadline(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-remote-preset-", dir=output) as directory:
            folder = Path(directory)
            template = write_template(folder / "template.smbp")
            source = Path(copyfile(FIXTURE / f"{CASE}.cpp", folder / "qualify.cpp"))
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
            self.assertEqual(report["frames"], 14)
            self.assertEqual(report["modbus_replay"], {"transactions": 2, "ignored_replies": 0})
            for check in ("original_cpp_vs_il", "reverse_cpp_vs_il", "generated_smbp_vs_il",
                          "expected_trace", "frontend_optimization_comparison"):
                self.assertTrue(report[check], check)
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            # Preserve the old Q if it was already high when the new P arrived.
            mutant = folder / "completed-timer-not-restarted.cpp"
            code = source.read_text()
            reset = "qualification.execute(false);"
            self.assertEqual(code.count(reset), 1)
            mutant.write_text(code.replace(reset, "if (!was_ready) { " + reset + " }"))

            replay = folder / "replay"
            failed = subprocess.run([CLI, "check", mutant, *options, "--save-counterexample", replay],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 4 (new-preset-arrives-at-old-deadline) %Q0.0", failed.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 4)
            self.assertEqual(record["frames"], 14)
            routes = record["scan_observations"]["routes"]
            for name in ("original C++", "generated SMBP"):
                with self.subTest(route=name):
                    observed = routes[name]
                    for pin in ("%Q0.0", "%Q0.1", "%Q0.2", "%Q0.3", "%Q0.5", "%Q0.6", "%Q1.0", "%Q1.15"):
                        self.assertTrue(observed["outputs"][pin]["raw"], pin)
                    self.assertFalse(observed["outputs"]["%Q0.4"]["raw"])
                    for address, value in (("%MW100", 4), ("%MW101", -32767),
                                           ("%MW102", 4), ("%MW103", 2)):
                        self.assertEqual(observed["words"][address]["signed"], value, address)
                    self.assertEqual(observed["modbus_start_scans"], [2])
                    self.assertEqual(observed["modbus_transport_events"],
                                     [{"transaction": 1, "action": "reply delivered"}])
                    self.assertEqual(observed["modbus_reply_origins"],
                                     [{"transaction": 1, "source_transaction": 1, "reply": 1}])
                    self.assertEqual(observed["modbus_discards"], [])

            for original in (source, mutant, template, trace, expected, script):
                original.unlink()
            repeated = subprocess.run([CLI, *record["argv"]], cwd=replay, capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), record["diagnostic"])
