"""Prove and measure the explicit native phase dispatch variant."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.compiler_reliability.compare_ladder import HERE, TEMPLATE, compare, measure
from m200.frontend import compile_source
from m200.il import Machine, validate_frames
from m200.jsonio import loads
from m200.project import load_project, write_project
from m200.proof_replay import replay_proof
from m200.series_proof import Proof


FAMILY = "native_phase_dispatch_translation_validation"


class NativePhaseDispatchTests(unittest.TestCase):
    def setUp(self):
        self.program = compile_source(HERE / "interlock" / "interlock.cpp")

    def test_benchmark_without_native_options_reports_both_default_cases(self):
        with TemporaryDirectory() as directory:
            result = compare(Path(directory), None)
        for name, scans in (("interlock", 40), ("feedback", 48)):
            with self.subTest(case=name):
                case = result["cases"][name]
                self.assertEqual(case["literal_scans_verified"], scans)
                self.assertIn("latest", case["artifacts"])

    def test_opt_in_exports_a_proved_variant_with_a_lower_scan_bound(self):
        fixture = HERE / "interlock"
        trace = validate_frames(loads((fixture / "trace.json").read_text()))
        expected = loads((fixture / "expected.json").read_text())
        with TemporaryDirectory() as directory:
            baseline = Path(directory) / "baseline.smbp"
            trial = Path(directory) / "dispatch.smbp"
            default = write_project(self.program, TEMPLATE, baseline)
            mapping = {}
            promoted = write_project(self.program, TEMPLATE, trial,
                                     optimize_scan_dispatch=True, source_mapping=mapping)
            self.assertEqual(promoted.metadata[FAMILY]["proved"], 1)
            self.assertNotIn(FAMILY, default.metadata)
            original, compiled = map(load_project, (baseline, trial))
            self.assertEqual(compiled.rungs, promoted.rungs)
            original_metrics, trial_metrics = (measure(path, trace, expected) for path in (baseline, trial))

        self.assertEqual(len(compiled.rungs) - len(original.rungs), 5)
        self.assertEqual(trial_metrics["completed_mast_scan_il"]["structural_upper_bound"], 68)
        self.assertEqual(original_metrics["completed_mast_scan_il"]["structural_upper_bound"], 67)
        self.assertEqual(trial_metrics["memory_allocation"], original_metrics["memory_allocation"])
        self.assertEqual(compiled.rungs[7], ["LD [%MW50=1]", "JMPC %L0"])
        self.assertTrue(any(location.get("line") == 22 for location in mapping["master"]["rungs"][7]["origins"]))
        self.assertEqual(len(mapping["master"]["rungs"]), len(compiled.rungs))

    def test_inconclusive_dispatch_proof_retains_the_baseline(self):
        from m200.ladder_lowering import prove_series

        def budget(*args, **scope):
            if scope.get("forward_jumps"):
                return Proof("inconclusive", "forced proof limit")
            return prove_series(*args, **scope)

        with TemporaryDirectory() as directory:
            path = Path(directory) / "fallback.smbp"
            with patch("m200.ladder_lowering.prove_series", side_effect=budget):
                fallback = write_project(self.program, TEMPLATE, path, optimize_scan_dispatch=True)
            self.assertEqual(load_project(path).rungs, self.program.rungs)
        self.assertEqual(fallback.metadata[FAMILY],
                         {"inconclusive": 1, "first_inconclusive": "forced proof limit"})

    def test_rejected_benchmark_variant_is_replayable_from_comparison_report(self):
        from m200.ladder_lowering import _phase_dispatch_candidate

        def skip_phase_read(program, original, labels):
            candidate = _phase_dispatch_candidate(program, original, labels)
            if candidate is None:
                return None
            timer, rungs = candidate
            bypass = [["LD 1", "JMPC %L2"], *rungs[1:], ["%L2:", "LD 0", "R %Q0.0"]]
            return timer, bypass

        with TemporaryDirectory() as directory:
            with patch("m200.ladder_lowering._phase_dispatch_candidate", side_effect=skip_phase_read):
                result = compare(Path(directory), None, scan_dispatch=True)
            cases = result["cases"]["interlock"]["artifacts"]
            self.assertEqual(cases["scan_dispatch"]["peak_executed_il"], 70)
        reproduced = replay_proof(result, family=f"interlock/{FAMILY}")
        self.assertEqual(reproduced["status"], "counterexample_reproduced")
        self.assertIn("first read fault changes", reproduced["observed_differences"])

    def test_dispatch_does_not_expand_past_the_instruction_limit(self):
        limit = sum(map(len, self.program.rungs))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "at-limit.smbp"
            with patch("m200.il.MAX_TASK_INSTRUCTIONS", limit):
                generated = write_project(self.program, TEMPLATE, path, optimize_scan_dispatch=True)
                self.assertEqual(load_project(path).rungs, self.program.rungs)
        self.assertNotIn(FAMILY, generated.metadata)

    def test_continuation_with_an_existing_label_keeps_its_rungs(self):
        self.program.rungs[9].insert(0, "%L7:")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "original-continuation.smbp"
            generated = write_project(self.program, TEMPLATE, path, optimize_scan_dispatch=True)
            self.assertEqual(load_project(path).rungs, self.program.rungs)
        self.assertNotIn(FAMILY, generated.metadata)

    def test_existing_labels_are_reserved_for_their_original_targets(self):
        self.program.rungs.extend([
            ["LD 0", "JMPC %L0"], ["%L0:", "LD 0", "R %Q0.0"],
        ])
        self.program.metadata["rung_origins"].extend([{}, {}])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "dispatch.smbp"
            write_project(self.program, TEMPLATE, path, optimize_scan_dispatch=True)
            machine = Machine(load_project(path))
        self.assertEqual(machine.program.rungs[7], ["LD [%MW50=1]", "JMPC %L1"])
        self.assertEqual(machine.program.rungs[-2:], self.program.rungs[-2:])
        self.assertEqual(set(machine.context_labels[None]), {"%L0", "%L1", "%L2"})
