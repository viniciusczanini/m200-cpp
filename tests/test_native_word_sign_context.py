"""Recover a proved WORD sign contact after an opaque Ladder rung."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from m200.frontend import compile_source
from m200.il import Machine
from m200.model import CompileError, fail
from m200.project import load_project


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_tm3dq16t.smbp"
CLI = str(ROOT / "m200c")
FAMILY = "native_word_sign_translation_validation"


class NativeWordSignContextTests(unittest.TestCase):
    def test_sign_proof_restarts_after_opaque_read_without_moving_its_effects(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="native-sign-context-", dir=output) as directory:
            folder = Path(directory)
            for name, guard in (("full", ""), ("conditional", "if (plc::input(0)) ")):
                with self.subTest(name=name):
                    source = folder / f"{name}.cpp"
                    source.write_text(
                        '#include <plc.hpp>\nvoid scan() {\n'
                        '    plc::output(0, plc::read_bit("%S15"));\n'
                        f'    {guard}plc::write_word(20, -1);\n'
                        '    plc::output(31, plc::read_word(20) < 0);\n'
                        '    plc::write_word(21, 123);\n'
                        '}\n'
                    )
                    build = folder / name
                    compiled = subprocess.run(
                        [CLI, "compile", source, "--template", TEMPLATE, "-o", build],
                        capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(compiled.returncode, 0, compiled.stderr)
                    report = json.loads(compiled.stdout)["metadata"]
                    native = load_project(build / "program.smbp")
                    if name == "full":
                        self.assertEqual(report[FAMILY], {"proved": 1})
                        self.assertIn(["LD %MW20:X15", "ST %Q1.15"], native.rungs)
                    else:
                        self.assertEqual(report[FAMILY]["disproved"], 1)
                        self.assertIn(["LD [%MW20=%MW20]", "AND %MW20:X15", "ST %Q1.15"],
                                      native.rungs)
                        replayed = subprocess.run(
                            [CLI, "replay-proof", build / "report.json", "--family", FAMILY],
                            capture_output=True, text=True, timeout=30,
                        )
                        self.assertEqual(replayed.returncode, 0, replayed.stderr)
                        witness = json.loads(replayed.stdout)
                        self.assertEqual(witness["observations"]["original"]["fault"], "%MW20")
                        self.assertIsNone(witness["observations"]["candidate"]["fault"])

                    for program in (compile_source(source, tm3dq16t=True), native):
                        for permit, define in ((False, True), (True, False), (True, True)):
                            events = []

                            def adapter(action, address, value):
                                self.assertEqual((action, address, value), ("read_bit", "%S15", None))
                                events.append((machine.words[20], machine.words[21], machine.outputs[31]))
                                if not permit:
                                    fail("controller condition unavailable")
                                return True

                            machine = Machine(program, boolean_runtime=adapter)
                            machine.words[20] = 0x8000
                            machine.indeterminate.words[20] = (1, "retained word unavailable")
                            if not permit:
                                with self.assertRaisesRegex(CompileError, "controller condition unavailable"):
                                    machine.step({0: define})
                                self.assertFalse(machine.outputs[0])
                            elif name == "conditional" and not define:
                                with self.assertRaisesRegex(CompileError, "retained word unavailable"):
                                    machine.step({0: False})
                                self.assertTrue(machine.outputs[0])
                            else:
                                image = machine.step({0: define})
                                self.assertTrue(image[0])
                                self.assertTrue(image[31])
                                self.assertEqual(machine.words[21], 123)
                            self.assertEqual(events, [(0x8000, 0, False)])
                            if not permit or (name == "conditional" and not define):
                                self.assertFalse(machine.outputs[31])
                                self.assertEqual(machine.words[21], 0)
