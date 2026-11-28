"""Keep pre-fault TM3 writes and resume pending Modbus at the same time."""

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
CASE = "tm3_interrupted_scan"


class Tm3InterruptedScanTests(unittest.TestCase):
    def test_failed_scan_preserves_effects_and_pending_reply_without_advancing_time(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-interrupted-scan-", dir=output) as directory:
            folder = Path(directory)
            template = write_template(folder / "template.smbp")
            source = Path(copyfile(FIXTURE / f"{CASE}.cpp", folder / "resume.cpp"))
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
            self.assertEqual(report["frames"], 12)
            self.assertEqual(report["expected_fault_scans"], [3])
            self.assertEqual(report["native_comparisons_through_scan"], 2)
            self.assertEqual(report["modbus_replay"], {"transactions": 2, "ignored_replies": 0})
            for check in ("original_cpp_vs_il", "reverse_cpp_vs_il", "generated_smbp_vs_il",
                          "expected_trace", "frontend_optimization_comparison"):
                self.assertTrue(report[check], check)
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            # A reply pending through the fault must not bypass the inhibit.
            mutant = folder / "ignored-inhibit.cpp"
            code = source.read_text()
            guard = "if (reader.done() && !inhibited)"
            self.assertEqual(code.count(guard), 1)
            mutant.write_text(code.replace(guard, "if (reader.done())"))

            replay = folder / "replay"
            failed = subprocess.run([CLI, "check", mutant, *options, "--save-counterexample", replay],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 6 (reply-at-99ms-cannot-bypass-retained-inhibit) %Q0.4", failed.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 6)
            self.assertEqual(record["frames"], 12)
            observations = record["scan_observations"]
            self.assertEqual(observations["expected_fault_scans"], [3])
            routes = observations["routes"]
            for name in ("generated IL", "generated SMBP", "IL without frontend optimizations",
                         "SMBP without frontend optimizations", "generated IL with distinct temporaries",
                         "generated SMBP with distinct temporaries"):
                with self.subTest(route=name):
                    observed = routes[name]
                    self.assertEqual(observed["status"], "completed")
                    for pin in ("%Q0.1", "%Q0.3", "%Q0.4", "%Q0.6", "%Q1.0", "%Q1.2", "%Q1.13", "%Q1.15"):
                        self.assertEqual(observed["outputs"][pin], {"raw": True, "quality": "known"}, pin)
                    self.assertFalse(observed["outputs"]["%Q0.0"]["raw"])
                    self.assertEqual(observed["words"]["%MW100"]["signed"], -24571)
                    self.assertEqual(observed["words"]["%MW103"]["signed"], 0)
                    self.assertEqual(observed["words"]["%MW122"],
                                     {"raw": 7, "signed": None, "unknown_mask": 65535})
                    self.assertEqual(observed["arithmetic_status"], {"%S18": True})
                    self.assertEqual(observed["modbus_start_scans"], [2])
                    self.assertEqual(observed["modbus_transport_events"],
                                     [{"transaction": 1, "action": "reply delivered"}])
                    self.assertEqual(observed["modbus_reply_origins"],
                                     [{"transaction": 1, "source_transaction": 1, "reply": 1}])
                    self.assertEqual(observed["modbus_discards"], [])
            for name in ("original C++", "reconstructed IL C++", "reconstructed SMBP C++"):
                with self.subTest(route=name):
                    self.assertEqual(routes[name]["status"], "unavailable")
                    self.assertEqual(routes[name]["failed_at"], 3)
                    self.assertIsNone(routes[name]["outputs"])

            for original in (source, mutant, template, trace, expected, script):
                original.unlink()
            repeated = subprocess.run([CLI, *record["argv"]], cwd=replay, capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), record["diagnostic"])
