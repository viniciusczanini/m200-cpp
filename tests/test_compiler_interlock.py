"""Check the break-before-make contract against independent scan expectations."""

import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
import unittest

from m200.frontend import compile_source
from m200.il import Machine, validate_frames
from m200.model import Program
from m200.native import observe_native
from m200.project import load_project, write_project
from m200.proof_replay import replay_proof


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/compiler_reliability/interlock"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_timer_10ms.smbp"
WORDS = (50, 51, 52, 53)


class CompilerInterlockTests(unittest.TestCase):
    def test_interlock_requires_neutral_and_a_fresh_edge_after_dead_time(self):
        source = FIXTURE / "interlock.cpp"
        frames = validate_frames(json.loads((FIXTURE / "trace.json").read_text()))
        expected = json.loads((FIXTURE / "expected.json").read_text())
        reference = Program.from_dict(json.loads((FIXTURE / "reference.json").read_text()))
        compiled = compile_source(source)
        unoptimized = compile_source(source, optimize=False)
        self.assertEqual(len(frames), len(expected))
        self.assertEqual(len(compiled.rungs), 24)
        self.assertEqual(sum(map(len, compiled.rungs)), 73)
        proof = compiled.metadata["arming_load_translation_validation"]
        self.assertEqual((proof["disproved"], proof["proved"]), (1, 1))
        self.assertEqual(proof["counterexamples"][0]["reason"], "first read fault changes")
        witness = replay_proof(proof["counterexamples"][0])
        self.assertEqual(witness["status"], "counterexample_reproduced")
        self.assertIsNotNone(witness["observations"]["original"]["fault"])
        self.assertIsNone(witness["observations"]["candidate"]["fault"])

        with TemporaryDirectory() as directory:
            self.assert_route("C++ SDK", observe_native(source, frames, watch_words=WORDS), expected)
            for name, program in (
                ("handwritten IL", reference),
                ("optimized C++", compiled),
                ("unoptimized C++", unoptimized),
            ):
                output = Path(directory) / f"{name}.smbp"
                write_project(program, TEMPLATE, output)
                self.assert_route(name, self.observe(program, frames), expected)
                self.assert_route(f"{name} SMBP", self.observe(load_project(output), frames), expected)

    def test_interlock_invariants_hold_through_adversarial_inputs(self):
        rng = Random(20047)
        frames = [
            {
                "inputs": {str(index): bool(rng.randrange(2)) for index in range(3)},
                "dt_ms": rng.choice((0, 1, 999, 1000, 3999, 4000, 4500)),
            }
            for _ in range(512)
        ]
        reference = Program.from_dict(json.loads((FIXTURE / "reference.json").read_text()))
        source = FIXTURE / "interlock.cpp"
        native = observe_native(source, frames, watch_words=WORDS)
        compiled = compile_source(source)
        with TemporaryDirectory() as directory:
            output = Path(directory) / "interlock.smbp"
            write_project(compiled, TEMPLATE, output)
            generated = self.observe(load_project(output), frames)
            baseline = self.observe(reference, frames)
            previous_requests = (False, False)
            previous_direction = 0
            needs_neutral = True
            stopped_at = None
            now = 0
            starts = set()
            for scan, (frame, actual, want, source_row) in enumerate(
                zip(frames, generated, baseline, native), 1
            ):
                with self.subTest(scan=scan):
                    self.assertEqual(actual, want)
                    self.assertEqual(source_row, want)
                    outputs, _ = actual
                    a, b, permission = (frame["inputs"][str(index)] for index in range(3))
                    self.assertFalse(outputs[0] and outputs[1])
                    direction = int(outputs[0]) + 2 * int(outputs[1])
                    if not permission or (a and b):
                        self.assertEqual(direction, 0)
                        needs_neutral = True
                    elif not a and not b:
                        needs_neutral = False
                    if previous_direction and direction != previous_direction:
                        self.assertEqual(direction, 0)
                        stopped_at = now
                    if direction and not previous_direction:
                        requests = (a, b)
                        self.assertTrue(requests[direction - 1])
                        self.assertFalse(previous_requests[direction - 1])
                        self.assertFalse(needs_neutral)
                        if stopped_at is not None:
                            self.assertGreaterEqual(now - stopped_at, 4000)
                        needs_neutral = True
                        starts.add(direction)
                    previous_requests = (a, b)
                    previous_direction = direction
                    now += frame["dt_ms"]
            self.assertEqual(starts, {1, 2})

    @staticmethod
    def observe(program, frames):
        machine = Machine(program)
        for frame in frames:
            outputs = machine.step(frame.get("inputs", {}), frame.get("dt_ms", 10))
            yield outputs, [machine.words[address] for address in WORDS]

    def assert_route(self, route, rows, expected):
        rows = list(rows)
        self.assertEqual(len(rows), len(expected), route)
        for scan, (actual, want) in enumerate(zip(rows, expected), 1):
            with self.subTest(route=route, scan=scan, scenario=want["label"]):
                outputs, words = actual
                self.assertFalse(outputs[0] and outputs[1])
                self.assertEqual(sum(bit << i for i, bit in enumerate(outputs)), want["mask"])
                for address, value in zip(WORDS, words):
                    self.assertEqual(value, want["words"][str(address)], f"%MW{address}")
