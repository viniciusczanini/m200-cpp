"""The native optimization choice survives normal publication and trace replay."""

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from hashlib import sha256

from examples.compiler_reliability.compare_ladder import HERE, TEMPLATE
from m200.cli import main
from m200.flow import destinations
from m200.frontend import compile_source
from m200.model import Program
from m200.project import load_project, write_project


BIT_PROOFS = "native_bit_compaction_translation_validation"


class SmbpOptimizationCLITests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.fixture = HERE / "interlock"
        self.source = self.fixture / "interlock.cpp"

    def run_cli(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                status = main([str(arg) for arg in arguments])
            except SystemExit as exit:
                status = exit.code
        return status, stdout.getvalue(), stderr.getvalue()

    def test_scan_choice_is_reported_and_publishes_the_proved_smbp(self):
        build = self.root / "build"
        status, stdout, stderr = self.run_cli(
            "compile", self.source, "--template", TEMPLATE, "-o", build, "--optimize-smbp", "scan",
        )
        self.assertEqual(status, 0, stderr)
        result = json.loads(stdout)
        self.assertEqual(result, json.loads((build / "report.json").read_text()))
        self.assertEqual(result["smbp_optimization"], "scan")
        self.assertEqual(result["metadata"]["native_phase_dispatch_translation_validation"]["proved"], 1)
        self.assertEqual(result["metadata"]["native_edge_scan_translation_validation"]["proved"], 1)
        self.assertEqual(result["generated_project_resources"]["rungs"], 25)
        self.assertEqual(result["generated_project_resources"]["memory_bits"], 6)

    def test_default_exports_the_smaller_proved_project_without_jumps(self):
        build = self.root / "default"
        status, stdout, stderr = self.run_cli(
            "compile", self.source, "--template", TEMPLATE, "-o", build,
        )
        self.assertEqual(status, 0, stderr)
        result = json.loads(stdout)
        proof = result["metadata"]["native_edge_scan_translation_validation"]
        self.assertEqual(proof, {"proved": 1, "instructions_removed": 3})
        self.assertNotIn("native_phase_dispatch_translation_validation", result["metadata"])
        self.assertEqual(result["generated_project_resources"]["rungs"], 22)
        self.assertFalse(destinations(load_project(build / "program.smbp")))

    def test_memory_check_preserves_the_native_choice_in_its_replay(self):
        expected = self.root / "oracle.json"
        oracle = json.loads((self.fixture / "expected.json").read_text())
        oracle[1]["mask"] ^= 1
        expected.write_text(json.dumps(oracle))
        replay = self.root / "replay"
        status, _, stderr = self.run_cli(
            "check", self.source, "--template", TEMPLATE, "--trace", self.fixture / "trace.json",
            "--expect", expected, "--save-counterexample", replay, "--optimize-smbp", "memory",
        )
        self.assertEqual(status, 1, stderr)
        self.assertIn("at scan 2", stderr)
        record = json.loads((replay / "replay.json").read_text())
        self.assertEqual(record["argv"][-2:], ["--optimize-smbp", "memory"])

    def test_memory_choice_exports_three_bits_and_maps_the_actual_rungs(self):
        build = self.root / "memory"
        status, stdout, stderr = self.run_cli(
            "compile", self.source, "--template", TEMPLATE, "-o", build, "--optimize-smbp", "memory",
        )
        self.assertEqual(status, 0, stderr)
        result = json.loads(stdout)
        self.assertEqual(result["smbp_optimization"], "memory")
        self.assertIn(BIT_PROOFS, result["metadata"])
        self.assertEqual(result["generated_project_resources"]["memory_bits"], 3)
        self.assertEqual(result["metadata"][BIT_PROOFS]["reused_conflict_bits"], 1)
        self.assertEqual(load_project(build / "program.smbp").rungs[-1], ["LD %M2", "ST %Q0.5"])
        self.assertEqual(result["artifacts"]["program.smbp"], sha256((build / "program.smbp").read_bytes()).hexdigest())
        source_map = json.loads((build / "source-map.json").read_text())
        rows = source_map["smbp"]["master"]["rungs"]
        self.assertEqual(len(rows), result["generated_project_resources"]["rungs"])
        self.assertTrue(all(row["origins"] for row in rows))

    def test_native_compaction_does_not_trust_ownership_in_serialized_il(self):
        source = compile_source(self.source)
        exported_ir = source.as_dict()
        self.assertNotIn("_compiler_owned_bits", exported_ir)
        imported = Program.from_dict({
            **exported_ir,
            "metadata": {**exported_ir["metadata"], "_compiler_owned_bits": list(source._compiler_owned_bits)},
        })
        self.assertFalse(imported._compiler_owned_bits)
        scan = write_project(source, TEMPLATE, self.root / "scan.smbp", optimize_scan_dispatch=True)
        memory = write_project(imported, TEMPLATE, self.root / "memory.smbp", optimization="memory")
        self.assertEqual(memory.rungs, scan.rungs)
        self.assertNotIn(BIT_PROOFS, memory.metadata)

    def test_an_optimization_choice_requires_an_smbp_profile_before_staging(self):
        build = self.root / "build"
        status, _, stderr = self.run_cli(
            "compile", self.source, "-o", build, "--optimize-smbp", "memory",
        )
        self.assertEqual(status, 1, stderr)
        self.assertIn("requires an SMBP template", stderr)
        self.assertFalse(build.exists())
