"""Check ordered expansion reads across retained return and ordinary RUN."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from examples.compiler_reliability.modbus_replay.make_tm3_retry_template import write_template
from m200.frontend import compile_source
from m200.project import write_project


ROOT = Path(__file__).resolve().parents[1]
CLI = str(ROOT / "m200c")
FIXTURE = ROOT / "examples/compiler_reliability/modbus_replay"
SOURCE = FIXTURE / "tm3_warm_image.cpp"
PACKED_RESET = ["LD %S13", "[%Q1.0:16:=0]"]


class Tm3RetainedImageTests(unittest.TestCase):
    def run_cli(self, arguments, **options):
        return subprocess.run([CLI, *map(str, arguments)], capture_output=True,
                              text=True, timeout=30, **options)

    def test_expansion_reset_then_mirror_read_across_retained_return_and_run(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="tm3-warm-image-", dir=output) as directory:
            folder = Path(directory)
            template = folder / "template.smbp"
            write_template(template)
            program = compile_source(SOURCE, tm3dq16t=True)
            self.assertEqual(program.metadata["output_reset_translation_validation"], {"proved": 2})
            packed = write_project(program, template, folder / "packed.smbp")
            self.assertEqual(packed.rungs.count(PACKED_RESET), 1)

            scalar = deepcopy(program)
            scalar.metadata.pop("rung_origins", None)
            reset_at = scalar.rungs.index(PACKED_RESET)
            resets = [["LD %S13", f"R %Q1.{bit}"] for bit in range(16)]
            scalar.rungs[reset_at:reset_at + 1] = resets
            reference = folder / "scalar.smbp"
            imported_scalar = write_project(scalar, template, reference)
            self.assertEqual(imported_scalar.rungs[reset_at:reset_at + 16], resets)

            options = [
                "--template", template, "--reference", reference,
                "--trace", FIXTURE / "tm3_warm_image_trace.json",
                "--expect", FIXTURE / "tm3_warm_image_expected.json",
                "--modbus-script", FIXTURE / "tm3_warm_image_modbus.json",
                "--compare-unoptimized", "--compare-unshared",
            ]
            correct = self.run_cli(["check", SOURCE, *options])
            self.assertEqual(correct.returncode, 0, correct.stderr)
            report = json.loads(correct.stdout)
            self.assertEqual(report["frames"], 17)
            self.assertEqual(report["modbus_replay"], {"transactions": 3, "ignored_replies": 2})
            self.assertTrue(report["expected_trace"])
            self.assertTrue(report["temporary_allocation_comparison"]["smbp_checked"])

            mutant = folder / "read-before-clear.cpp"
            text = SOURCE.read_text()
            branch = "    if (warm || reader.error())"
            mirror = "plc::output(0, plc::output_state(16));"
            self.assertEqual(text.count(branch), 1)
            self.assertEqual(text.count(mirror), 1)
            mutant.write_text(text.replace(
                branch, "    const bool old_mirror = warm && plc::output_state(16);\n" + branch,
            ).replace(mirror, "plc::output(0, old_mirror || plc::output_state(16));"))

            replay = folder / "replay"
            failed = self.run_cli(["check", mutant, *options, "--save-counterexample", replay])
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn("scan 9 (retained-return-clears-before-mirror-read) %Q0.0", failed.stderr)
            saved = json.loads((replay / "replay.json").read_text())
            self.assertEqual(saved["first_failing_scan"], 9)
            self.assertEqual(saved["frames"], 17)
            observed = saved["scan_observations"]["routes"]["original C++"]
            self.assertTrue(observed["outputs"]["%Q0.0"]["raw"])
            self.assertTrue(observed["outputs"]["%Q0.1"]["raw"])
            self.assertFalse(observed["outputs"]["%Q1.0"]["raw"])
            self.assertEqual(observed["words"]["%MW100"]["signed"], -32767)
            self.assertEqual(observed["modbus_transport_events"], [])
            for path in (mutant, template, reference):
                path.unlink()
            repeated = self.run_cli(saved["argv"], cwd=replay)
            self.assertEqual(repeated.returncode, 1, repeated.stderr)
            self.assertEqual(repeated.stderr.strip(), saved["diagnostic"])
