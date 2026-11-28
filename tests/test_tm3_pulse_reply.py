"""A new TP can start only on a fresh reply, even when permission returns."""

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
CASE = "tm3_pulse_reply"


class Tm3PulseReplyTests(unittest.TestCase):
    def test_retired_duplicate_and_held_done_cannot_restart_expired_pulse(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-pulse-reply-", dir=output) as directory:
            folder = Path(directory)
            template = write_template(folder / "template.smbp")
            source = Path(copyfile(FIXTURE / f"{CASE}.cpp", folder / "pulse.cpp"))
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
            self.assertEqual(report["frames"], 15)
            self.assertEqual(report["modbus_replay"], {"transactions": 3, "ignored_replies": 1})
            for check in ("original_cpp_vs_il", "reverse_cpp_vs_il", "generated_smbp_vs_il",
                          "expected_trace", "frontend_optimization_comparison"):
                self.assertTrue(report[check], check)
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            # Returning permission creates a new edge if DONE is still held.
            mutant = folder / "held-done-triggers-pulse.cpp"
            code = source.read_text()
            trigger = "command_pulse.update(fresh && permit)"
            self.assertEqual(code.count(trigger), 1)
            mutant.write_text(code.replace(trigger, "command_pulse.update(reader.done() && permit)"))

            replay = folder / "replay"
            failed = subprocess.run([CLI, "check", mutant, *options, "--save-counterexample", replay],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 5 (permit-returns-at-expiry-with-retired-duplicate) %Q0.0", failed.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 5)
            self.assertEqual(record["frames"], 15)
            routes = record["scan_observations"]["routes"]
            for name in ("original C++", "generated SMBP"):
                with self.subTest(route=name):
                    observed = routes[name]
                    for pin in ("%Q0.0", "%Q0.1", "%Q0.2", "%Q0.4", "%Q1.0", "%Q1.15"):
                        self.assertTrue(observed["outputs"][pin]["raw"], pin)
                    for pin in ("%Q0.3", "%Q0.5", "%Q0.6"):
                        self.assertFalse(observed["outputs"][pin]["raw"], pin)
                    for address, value in (("%MW100", -32767), ("%MW101", 0),
                                           ("%MW102", -32767), ("%MW103", 0)):
                        self.assertEqual(observed["words"][address]["signed"], value, address)
                    self.assertEqual(observed["modbus_start_scans"], [2])
                    self.assertEqual(observed["modbus_transport_events"], [])
                    self.assertNotIn("modbus_reply_origins", observed)
                    self.assertEqual(observed["modbus_discards"],
                                     [{"transaction": 1, "reply": 2, "reason": "retired"}])

            for original in (source, mutant, template, trace, expected, script):
                original.unlink()
            repeated = subprocess.run([CLI, *record["argv"]], cwd=replay, capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), record["diagnostic"])
