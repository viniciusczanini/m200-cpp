"""Pin the ordering of dynamic TOF ticks and source writes at RUN."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/compiler_reliability/tof_deadline_preset"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_timer_options_behavior.smbp"


class TimerDeadlinePresetTests(unittest.TestCase):
    def test_run_deadline_preserves_expiry_and_writes_preset_for_next_cycle(self):
        source = FIXTURE / "deadline_preset.cpp"
        options = [
            "--template", str(TEMPLATE), "--trace", str(FIXTURE / "trace.json"),
            "--compare-unoptimized", "--compare-unshared",
        ]
        full = FIXTURE / "expected.json"
        cli = str(ROOT / "m200c")
        healthy = subprocess.run([cli, "check", str(source), *options, "--expect", str(full)],
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(healthy.returncode, 0, healthy.stderr)
        report = json.loads(healthy.stdout)
        self.assertEqual(report["frames"], 15)
        self.assertTrue(report["generated_smbp_vs_il"])
        self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tof-deadline-preset-", dir=output) as directory:
            folder = Path(directory)
            mutant = folder / "skip-expired-preset.cpp"
            text = source.read_text()
            self.assertEqual(text.count("if (plc::input(1))"), 1)
            mutant.write_text(text.replace("if (plc::input(1))", "if (plc::input(1) && delay.done())"))
            command = [cli, "check", str(mutant), *options]

            without_preset = folder / "no-preset-observation.json"
            rows = json.loads(full.read_text())
            for row in rows:
                del row["words"]["71"]
            without_preset.write_text(json.dumps(rows))
            later = subprocess.run([*command, "--expect", str(without_preset)],
                                   capture_output=True, text=True, timeout=30)
            self.assertEqual(later.returncode, 1, later.stderr)
            self.assertIn("scan 14 (next-cycle-stays-on-at-old-30ms-limit) %Q0.0", later.stderr)

            replay = folder / "replay"
            earlier = subprocess.run([*command, "--expect", str(full), "--save-counterexample", str(replay)],
                                     capture_output=True, text=True, timeout=30)
            self.assertEqual(earlier.returncode, 1, earlier.stderr)
            self.assertIn("scan 10 (run-increase-at-exact-deadline) %MW71", earlier.stderr)
            saved = json.loads((replay / "replay.json").read_text())
            self.assertEqual(saved["first_failing_scan"], 10)
            self.assertEqual(saved["frames"], 10)
            mutant.unlink()
            rerun = subprocess.run([cli, *saved["argv"]], cwd=replay, capture_output=True, text=True, timeout=30)
            self.assertEqual(rerun.returncode, 1, rerun.stderr)
            self.assertEqual(rerun.stderr.strip(), saved["diagnostic"])
