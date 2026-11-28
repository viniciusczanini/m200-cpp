"""Exercise scan ordering with an independently written sorter reference."""

import json
from pathlib import Path
import tempfile
import unittest

from m200.frontend import compile_source
from m200.il import Machine, validate_frames
from m200.model import Program
from m200.native import observe_native
from m200.project import load_project, write_project


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/compiler_reliability"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_timer_10ms.smbp"
WORDS = (40, 41, 42, 43, 44)


class CompilerSequenceTests(unittest.TestCase):
    def test_sorter_matches_literal_scan_oracle_through_both_projects(self):
        source = FIXTURE / "sorter.cpp"
        frames = validate_frames(json.loads((FIXTURE / "sorter_trace.json").read_text()))
        expected = json.loads((FIXTURE / "sorter_expected.json").read_text())
        self.assertEqual(len(frames), len(expected))

        reference = Program.from_dict(json.loads((FIXTURE / "sorter_reference.json").read_text()))
        compiled = compile_source(source)
        with tempfile.TemporaryDirectory() as directory:
            native_path = Path(directory) / "reference.smbp"
            generated_path = Path(directory) / "sorter.smbp"
            write_project(reference, TEMPLATE, native_path)
            write_project(compiled, TEMPLATE, generated_path)
            routes = {
                "handwritten IL": reference,
                "exported reference": load_project(native_path),
                "compiled C++": compiled,
                "reopened compiler export": load_project(generated_path),
            }
            native_rows = observe_native(source, frames, watch_words=WORDS)
            self.assertEqual(len(native_rows), len(frames))
            for index, (actual, want) in enumerate(zip(native_rows, expected), 1):
                with self.subTest(route="C++ SDK", scan=index, scenario=want["label"]):
                    outputs, words = actual
                    self.assertEqual(sum(bit << i for i, bit in enumerate(outputs)), want["mask"])
                    for address, value in zip(WORDS, words):
                        self.assertEqual(value, want["words"][str(address)], f"%MW{address}")
            for route, program in routes.items():
                machine = Machine(program)
                for index, (frame, want) in enumerate(zip(frames, expected)):
                    with self.subTest(route=route, scan=index + 1, scenario=want["label"]):
                        outputs = machine.step(frame.get("inputs", {}), frame.get("dt_ms", 10), frame.get("timer_event"))
                        self.assertEqual(sum(bit << i for i, bit in enumerate(outputs)), want["mask"])
                        for address in WORDS:
                            self.assertEqual(machine.words[address], want["words"][str(address)], f"%MW{address}")
