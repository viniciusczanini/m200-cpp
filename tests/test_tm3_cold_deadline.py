"""Exercise cold power return at the Modbus deadline on the TM3 profile."""

import json
from pathlib import Path
from shutil import copyfile
import subprocess
from tempfile import TemporaryDirectory
import unittest

from examples.compiler_reliability.modbus_replay.make_tm3_retry_template import write_template


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/compiler_reliability/modbus_replay"
CASE = "tm3_cold_deadline"


class Tm3ColdDeadlineTests(unittest.TestCase):
    def run_cli(self, arguments, **options):
        return subprocess.run([str(ROOT / "m200c"), *map(str, arguments)], capture_output=True,
                              text=True, timeout=30, **options)

    def test_cold_deadline_blocks_held_start_and_replays_a_premature_clear(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-cold-deadline-", dir=output) as directory:
            folder = Path(directory)
            template = write_template(folder / "template.smbp")
            trace, expected, script = (
                Path(copyfile(FIXTURE / f"{CASE}_{name}.json", folder / f"{name}.json"))
                for name in ("trace", "expected", "modbus")
            )
            source = Path(copyfile(FIXTURE / f"{CASE}.cpp", folder / "poller.cpp"))
            options = [
                "--template", template, "--trace", trace, "--expect", expected,
                "--modbus-script", script, "--compare-unoptimized", "--compare-unshared",
            ]

            healthy = self.run_cli(["check", source, *options])
            self.assertEqual(healthy.returncode, 0, healthy.stderr)
            report = json.loads(healthy.stdout)
            self.assertEqual(report["frames"], 17)
            self.assertEqual(report["modbus_replay"], {"transactions": 3, "ignored_replies": 3})
            for check in ("original_cpp_vs_il", "reverse_cpp_vs_il", "generated_smbp_vs_il",
                          "expected_trace", "frontend_optimization_comparison"):
                self.assertTrue(report[check], check)
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            # Treating an idle reader with START held as an error wrongly
            # clears the last committed image on the first cold scan.
            mutant = folder / "clear-on-held-start.cpp"
            text = source.read_text()
            guard = "if (warm || reader.error())"
            self.assertEqual(text.count(guard), 1)
            mutant.write_text(text.replace(
                guard, "if (warm || reader.error() || (start && !reader.busy() && !reader.done()))",
            ))

            replay = folder / "replay"
            failed = self.run_cli(["check", mutant, *options, "--save-counterexample", replay])
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 8 (cold-at-deadline-retains-image-with-held-start) %Q0.0", failed.stderr)
            record = json.loads((replay / "replay.json").read_text())
            self.assertEqual(record["first_failing_scan"], 8)
            self.assertEqual(record["frames"], 17)
            routes = record["scan_observations"]["routes"]
            self.assertEqual(len(routes), 9)
            for name in ("original C++", "generated SMBP"):
                with self.subTest(route=name):
                    observed = routes[name]
                    for pin in ("%Q0.0", "%Q0.1", "%Q0.15", "%Q1.0", "%Q1.15"):
                        self.assertFalse(observed["outputs"][pin]["raw"], pin)
                    self.assertEqual(observed["words"]["%MW100"]["signed"], -32767)
                    self.assertEqual(observed["words"]["%MW102"]["signed"], 0)
                    self.assertEqual(observed["modbus_start_scans"], [2, 5])
                    self.assertEqual(observed["modbus_transport_events"], [])
                    self.assertEqual(observed["modbus_discards"], [])

            for original in (source, mutant, template, trace, expected, script):
                original.unlink()
            repeated = self.run_cli(record["argv"], cwd=replay)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), record["diagnostic"])
