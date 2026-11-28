"""Keep a pre-arm request from publishing at the final rearm step."""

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
CASE = "tm3_ordered_rearm"


class Tm3OrderedRearmTests(unittest.TestCase):
    def test_final_permit_cannot_authorize_a_request_already_inflight(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-ordered-rearm-", dir=output) as directory:
            folder = Path(directory)
            template = write_template(folder / "template.smbp")
            source = Path(copyfile(FIXTURE / f"{CASE}.cpp", folder / "rearm.cpp"))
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
            self.assertEqual(report["frames"], 22)
            self.assertEqual(report["modbus_replay"], {"transactions": 3, "ignored_replies": 0})
            for check in ("original_cpp_vs_il", "reverse_cpp_vs_il", "generated_smbp_vs_il",
                          "expected_trace", "frontend_optimization_comparison"):
                self.assertTrue(report[check], check)
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            # Current permission does not qualify an earlier accepted start.
            mutant = folder / "use-current-permission.cpp"
            code = source.read_text()
            guard = "if (fresh && armed && authorized_request)"
            self.assertEqual(code.count(guard), 1)
            mutant.write_text(code.replace(guard, "if (fresh && armed)"))

            replay = folder / "replay"
            failed = subprocess.run([CLI, "check", mutant, *options, "--save-counterexample", replay],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 17 (permit-and-reply-from-unarmed-request) %Q0.0", failed.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 17)
            self.assertEqual(record["frames"], 22)
            routes = record["scan_observations"]["routes"]
            for name in ("original C++", "generated SMBP"):
                with self.subTest(route=name):
                    observed = routes[name]
                    active_outputs = (
                        "%Q0.0", "%Q0.1", "%Q0.3", "%Q0.4", "%Q0.6", "%Q0.8",
                        "%Q1.0", "%Q1.2", "%Q1.13", "%Q1.15",
                    )
                    for pin in active_outputs:
                        self.assertTrue(observed["outputs"][pin]["raw"], pin)
                    for pin in ("%Q0.2", "%Q0.5", "%Q0.7"):
                        self.assertFalse(observed["outputs"][pin]["raw"], pin)
                    self.assertEqual(observed["words"]["%MW100"]["signed"], -24571)
                    self.assertEqual(observed["modbus_start_scans"], [4, 15])
                    self.assertEqual(observed["modbus_transport_events"],
                                     [{"transaction": 2, "action": "reply delivered"}])
                    self.assertEqual(observed["modbus_reply_origins"],
                                     [{"transaction": 2, "source_transaction": 2, "reply": 1}])
                    self.assertEqual(observed["modbus_discards"], [])

            for original in (source, mutant, template, trace, expected, script):
                original.unlink()
            repeated = subprocess.run([CLI, *record["argv"]], cwd=replay, capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), record["diagnostic"])
