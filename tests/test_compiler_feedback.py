"""Check timer, edge and fault arbitration in a supervised feedback loop."""

from itertools import product
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

from examples.compiler_reliability.compare_ladder import measure
from m200.cli import source_map
from m200.frontend import compile_source
from m200.il import Machine, validate_frames
from m200.model import Program
from m200.native import observe_native
from m200.numeric import Number
from m200.project import load_project, write_project
from m200.proof_replay import replay_proof
from m200.series_proof import Proof, prove_series


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/compiler_reliability/feedback"
SOURCE = FIXTURE / "feedback.cpp"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_timer_10ms.smbp"
EDITOR_TIMER_VALUES = TEMPLATE.with_name("official_tm200ce40t_timer_value_series.smbp")
WORDS = (70, 71, 72, 73, 74)


def load_oracle():
    frames = validate_frames(json.loads((FIXTURE / "feedback_trace.json").read_text()))
    expected = json.loads((FIXTURE / "feedback_expected.json").read_text())
    return frames, expected


def snapshot(outputs, words):
    return sum(value << pin for pin, value in enumerate(outputs)), dict(zip(map(str, WORDS), words))


def vm_observations(program, frames):
    machine = Machine(program)
    operands = tuple(Number("i16", f"%MW{index}") for index in WORDS)
    for frame in frames:
        outputs = machine.step(frame.get("inputs", {}), frame.get("dt_ms", 10))
        yield snapshot(outputs, [machine.read_number(operand) for operand in operands])


def frame(mask, dt_ms):
    return {"inputs": {str(pin): bool(mask & (1 << pin)) for pin in range(4)}, "dt_ms": dt_ms}


def transition_sweep():
    for first, second in product(range(16), repeat=2):
        # A stopped, de-energized preamble with a fresh ACK resets arbitration.
        # Sampling each mask both at entry and after a long interval exposes
        # threshold expiry and feedback stability across both orderings.
        yield from (
            frame(2, 30), frame(6, 10), frame(0, 10),
            frame(first, 20), frame(first, 30),
            frame(second, 10), frame(second, 10),
        )


def boundary_sweep():
    for command_age, feedback_age, inputs in product((49, 50, 51), (19, 20, 21), range(16)):
        yield from (
            frame(2, 60), frame(6, 20), frame(0, 20),
            frame(1, command_age - feedback_age), frame(9, feedback_age),
            frame(inputs, 1), frame(inputs, 19),
            frame(1, 21), frame(5, 10), frame(1, 10), frame(0, 10), frame(1, 10),
        )


def model_trace(frames):
    """Independent deadline model based on contiguous condition intervals."""
    command = stable = fault = False
    old_inputs = (False,) * 4
    feedback_started = mismatch_started = None
    feedback_level = False
    starts = faults = now = 0
    for frame in frames:
        inputs = frame["inputs"]
        levels = tuple(inputs.get(str(pin), False) for pin in range(4))
        start, stop, ack, feedback = levels
        start_edge = start and not old_inputs[0]
        ack_edge = ack and not old_inputs[2]
        old_inputs = levels
        if feedback_started is None or feedback_level != feedback:
            feedback_started = now
            feedback_level = feedback
        feedback_age = min(2, (now - feedback_started) // 10)
        if feedback_age == 2:
            stable = feedback

        start_allowed = start_edge and not any((command, stop, ack, fault, feedback, stable))
        command = not stop and (command or start_allowed)
        starts += start_allowed
        if command == stable:
            mismatch_started = None
        elif mismatch_started is None:
            mismatch_started = now
        mismatch_age = 0 if mismatch_started is None else min(5, (now - mismatch_started) // 10)
        timed_out = mismatch_age == 5
        if timed_out:
            faults += not fault
        reset_allowed = ack_edge and not any((command, feedback, stable))
        fault = timed_out or (fault and not reset_allowed)
        command = command and not timed_out
        up_age, down_age = (feedback_age, 0) if feedback else (0, feedback_age)
        mask_row, words = snapshot((command, stable, fault, timed_out), (up_age, down_age, mismatch_age, faults, starts))
        yield {"label": f"mask {sum(level << pin for pin, level in enumerate(levels))} at {now} ms", "mask": mask_row, "words": words}
        now += frame["dt_ms"]


class CompilerFeedbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        workspace = TemporaryDirectory(prefix="compiler-feedback-", dir=output)
        cls.addClassCleanup(workspace.cleanup)
        cls.folder = Path(workspace.name)
        reference = Program.from_dict(json.loads((FIXTURE / "feedback_reference.json").read_text()))
        programs = (
            ("handwritten", reference),
            ("optimized", compile_source(SOURCE)),
            ("unoptimized", compile_source(SOURCE, optimize=False)),
        )
        cls.routes = {}
        for route, program in programs:
            project = cls.folder / (route + ".smbp")
            write_project(program, TEMPLATE, project)
            cls.routes[route + " IL"] = program
            cls.routes[route + " SMBP"] = load_project(project)

    def assert_trace(self, frames, expected):
        self.assertEqual(len(frames), len(expected))
        routes = {route: vm_observations(program, frames) for route, program in self.routes.items()}
        routes["C++ SDK"] = (snapshot(*row) for row in observe_native(SOURCE, frames, watch_words=WORDS))
        for route, observations in routes.items():
            actual = list(observations)
            self.assertEqual(len(actual), len(expected), route)
            for scan, (seen, want) in enumerate(zip(actual, expected), 1):
                self.assertEqual(seen, (want["mask"], want["words"]), f"{route}, scan {scan}, {want['label']}")

    def test_hand_checked_trace_matches_all_routes(self):
        frames, expected = load_oracle()
        for simulated, literal in zip(model_trace(frames), expected):
            self.assertEqual((simulated["mask"], simulated["words"]), (literal["mask"], literal["words"]), literal["label"])
        self.assert_trace(frames, expected)

    def test_reset_overridden_by_timeout_set_shortens_the_worst_case(self):
        def without_context_proof(original, candidate, **scope):
            if (len(original) >= 2 and len(candidate) >= 2 and original[-2] == candidate[-1]
                    and original[-2][-1].startswith("S ")
                    and len(original[-1]) == len(candidate[-2]) + 1):
                return Proof("inconclusive", "forced override proof limit")
            return prove_series(original, candidate, **scope)

        with patch("m200.copy_fusion.prove_series", side_effect=without_context_proof):
            fallback = compile_source(SOURCE)
        optimized = self.routes["optimized IL"]
        key = "overridden_reset_translation_validation"
        self.assertEqual(optimized.metadata.get(key, {}).get("proved"), 1)
        self.assertEqual(fallback.metadata[key]["first_inconclusive"], "forced override proof limit")

        frames, expected = load_oracle()
        self.assertEqual(len(frames), 48)
        for program, variant, peak in ((fallback, "override-fallback", 50), (optimized, "override-optimized", 49)):
            with self.subTest(variant=variant):
                path = self.folder / (variant + ".smbp")
                write_project(program, TEMPLATE, path)
                result = measure(path, frames, expected)
                self.assertEqual((result["rungs"], result["memory_bits"], result["memory_words"]), (13, 4, 7))
                self.assertEqual(result["il_instructions"], peak + 9)
                self.assertEqual(result["peak_executed_il"], peak)
                self.assertEqual(result["completed_mast_scan_il"], {
                    "structural_upper_bound": peak, "completed_scans_in_trace": 48,
                    "sampled_peak_attains_bound": True,
                })
                allocation = ElementTree.parse(path).find(".//MemoryWordsMemoryAllocation")
                self.assertEqual((allocation.findtext("Allocation"), allocation.findtext("ForcedCount")), ("Manual", "75"))
        reset = next(i for i, rung in enumerate(optimized.rungs) if rung[0] == "LDR %I0.2")
        self.assertEqual(optimized.rungs[reset + 1][-1], "S %M2")
        origins = source_map(optimized)["rungs"]
        self.assertEqual(origins[reset]["origin"]["instruction_origins"][0]["line"], 14)
        self.assertEqual(origins[reset + 1]["origin"]["line"], 34)

        # The same action order without the prior feedback read changes the
        # retained latch image when the ACK path faults on unknown feedback.
        original = fallback.rungs[10:13]
        candidate = optimized.rungs[10:13]
        scope = {"private_bits": ["%M2"]}
        proof = prove_series(original, candidate, **scope)
        self.assertEqual((proof.status, proof.reason), ("disproved", "final bit image changes"))
        self.assertEqual(proof.counterexample["state"]["indeterminate"], ["%M1"])
        result = replay_proof({"original_rungs": original, "candidate_rungs": candidate,
                               "scope": scope, "witness": proof.counterexample})
        self.assertEqual(result["status"], "counterexample_reproduced")

    def test_consecutive_timer_values_keep_their_read_order_under_one_load(self):
        optimized = self.routes["optimized SMBP"]
        latest = [
            "LD 1", "OPER [%MW70:=%TM0.V]", "OPER [%MW71:=%TM1.V]", "[%MW72:=%TM2.V]",
        ]
        self.assertEqual([optimized.rungs[-1][0], *optimized.rungs[-1][-3:]], latest)
        compiled = self.routes["optimized IL"]
        move_lines = [
            number for number, line in enumerate(SOURCE.read_text().splitlines(), 1)
            if ".value()" in line
        ]
        origin = source_map(compiled)["rungs"][-1]["origin"]
        self.assertEqual([entry["line"] for entry in origin["instruction_origins"][-3:]], move_lines)
        project = ElementTree.parse(self.folder / "optimized.smbp")
        comment = list(project.iter("RungEntity"))[-1].findtext("MainComment")
        for line in move_lines:
            self.assertIn(f"feedback.cpp:{line}:", comment)

        def force_timer_value_fallback(original, candidate, **options):
            if latest in candidate:
                return Proof("inconclusive", "forced timer value proof limit")
            return prove_series(original, candidate, **options)

        with patch("m200.emission_cleanup.prove_series", side_effect=force_timer_value_fallback):
            conservative = compile_source(SOURCE)
        self.assertEqual(conservative.rungs[-3:], [
            ["LD 1", "[%MW70:=%TM0.V]"], ["LD 1", "[%MW71:=%TM1.V]"], ["LD 1", "[%MW72:=%TM2.V]"],
        ])
        self.assertEqual(sum(map(len, conservative.rungs)) - sum(map(len, compiled.rungs)), 3)
        self.assertEqual(conservative.metadata["timer_value_series_translation_validation"]["inconclusive"], 1)

        swapped = [latest[0], latest[2], latest[1], latest[3]]
        proof = prove_series(conservative.rungs[-3:], [swapped])
        self.assertEqual((proof.status, proof.reason), ("disproved", "public write order changes"))

    def test_editor_saved_series_updates_all_three_witness_words(self):
        evidence = json.loads(EDITOR_TIMER_VALUES.with_suffix(".provenance.json").read_text())
        self.assertEqual(sha256(EDITOR_TIMER_VALUES.read_bytes()).hexdigest(), evidence["sha256"])
        project = load_project(EDITOR_TIMER_VALUES)
        self.assertEqual(project.rungs[evidence["rung_index"]], evidence["rung"])
        vm = Machine(project)
        for mask, expected_mask, expected_values in ((0, 32, (0, 2, 0)), (8, 94, (2, 0, 5))):
            for _ in range(10):
                outputs = vm.step({3: bool(mask)}, 10)
            self.assertEqual(sum(output << index for index, output in enumerate(outputs)), expected_mask)
            self.assertEqual(tuple(vm.words[word] for word in (70, 71, 72)), expected_values)

    def test_legacy_template_expands_inline_operations_without_changing_observations(self):
        tree = ElementTree.parse(TEMPLATE)
        tree.getroot().find("ManagementLevel").text = "FunctLevelMan7_0"
        template = self.folder / "legacy-template.smbp"
        tree.write(template, encoding="utf-8")
        frames, expected = load_oracle()
        compiled = self.routes["optimized IL"]
        project = self.folder / "legacy-feedback.smbp"
        legacy = write_project(compiled, template, project)
        self.assertTrue(any(line.startswith("OPER ") for rung in compiled.rungs for line in rung))
        self.assertFalse(any(line.startswith("OPER ") for rung in legacy.rungs for line in rung))
        self.assertEqual(legacy.rungs[-3:], [
            ["LD 1", "[%MW70:=%TM0.V]"], ["LD 1", "[%MW71:=%TM1.V]"], ["LD 1", "[%MW72:=%TM2.V]"],
        ])
        for actual, want in zip(vm_observations(legacy, frames), expected):
            self.assertEqual(actual, (want["mask"], want["words"]), want["label"])

        source = FIXTURE.parent / "interlock/interlock.cpp"
        compiled_interlock = compile_source(source)
        selector = next(rung for rung in compiled_interlock.rungs if rung[-2:] == ["N", "[%MW51:=0]"])
        interlock = write_project(compiled_interlock, template, self.folder / "legacy-interlock.smbp")
        self.assertFalse(any(line.startswith("OPER ") for rung in interlock.rungs for line in rung))
        self.assertIn([selector[0], "[%MW51:=1]"], interlock.rungs)
        self.assertIn(["LDN " + selector[0][3:], "[%MW51:=0]"], interlock.rungs)

    def test_all_ordered_input_mask_pairs(self):
        frames = list(transition_sweep())
        self.assertEqual(len(frames), 7 * 16 * 16)
        self.assert_trace(frames, list(model_trace(frames)))

    def test_feedback_and_discrepancy_deadlines_with_competing_input_edges(self):
        frames = list(boundary_sweep())
        expected = list(model_trace(frames))
        boundaries = expected[5::12]
        self.assertEqual(len(boundaries), 144)
        self.assertTrue(any(row["mask"] & 8 for row in boundaries))
        self.assertTrue(any(row["mask"] & 1 for row in boundaries))
        self.assert_trace(frames, expected)

    def test_mutating_feedback_order_or_ack_edge_changes_observed_result(self):
        frames, expected = load_oracle()
        original = SOURCE.read_text()
        mutants = {
            "stale_feedback": (
                original.replace("const bool confirmed_high", "const bool previous_feedback = stable_feedback;\n    const bool confirmed_high")
                .replace("command != stable_feedback", "command != previous_feedback"),
                "feedback-on-deadline", 14,
            ),
            "held_ack": (
                original.replace("plc::input_rising(2)", "plc::input(2)"),
                "held-ack-after-recovery", 0,
            ),
        }
        for name, (source, first_wrong_label, changed_mask) in mutants.items():
            with self.subTest(mutation=name):
                self.assertNotEqual(source, original)
                path = self.folder / (name + ".cpp")
                path.write_text(source)
                machine = compile_source(path)
                observations = vm_observations(machine, frames)
                first_wrong = next(
                    (want, actual) for want, actual in zip(expected, observations)
                    if actual != (want["mask"], want["words"])
                )
                want, actual = first_wrong
                self.assertEqual(want["label"], first_wrong_label)
                self.assertEqual(actual[0], changed_mask)
