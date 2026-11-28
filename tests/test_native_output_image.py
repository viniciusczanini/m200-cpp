"""Keep a reconstructed native output image through ordinary STOP/RUN."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from m200.frontend import compile_source
from m200.il import Machine
from m200.model import CompileError, Program, SubroutineDefinition
from m200.native import observe_native
from m200.project import load_project, write_project
from m200.reverse import to_cpp


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_subroutine_sr63.smbp"
FRAMES = [
    {"inputs": {0: True, 1: True}, "dt_ms": 1},
    {"inputs": {}, "dt_ms": 1, "timer_event": "stop"},
    {"inputs": {}, "dt_ms": 1, "timer_event": "run"},
    {"inputs": {0: True, 2: True}, "dt_ms": 1},
    {"inputs": {0: True}, "dt_ms": 1},
]


def masks(rows):
    return [sum(bit << i for i, bit in enumerate(row)) for row in rows]


def observe(program):
    machine = Machine(program)
    return masks(machine.step(frame["inputs"], frame["dt_ms"], frame.get("timer_event"))
                 for frame in FRAMES)


class NativeOutputImageTests(unittest.TestCase):
    def setUp(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        work = TemporaryDirectory(prefix="native-output-image-", dir=output)
        self.addCleanup(work.cleanup)
        self.folder = Path(work.name)

    def test_output_image_declaration_cannot_hide_runtime_effects(self):
        cases = (
            ("void scan() { plc::NativeOutputImage local{}; }", "global scope"),
            ("plc::NativeOutputImage a{}, b{}; void scan() {}", "only one NativeOutputImage"),
            ("plc::NativeOutputImage image = (plc::output(0, true), plc::NativeOutputImage{}); "
             "void scan() {}", "empty initializer"),
        )
        source = self.folder / "configuration.cpp"
        for body, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic):
                source.write_text("#include <plc.hpp>\n" + body)
                with self.assertRaisesRegex(CompileError, diagnostic):
                    compile_source(source)

    def test_reconstructed_conditional_subroutine_preserves_held_output_after_run(self):
        for explicit_reset in (False, True):
            with self.subTest(explicit_reset=explicit_reset):
                master = [
                    ["LD %I0.0", "SR63"],
                    ["LD %Q0.0", "ST %Q0.1"],
                    ["LD 1", "ST %Q0.2"],
                ]
                if explicit_reset:
                    master.insert(0, ["LD %S13", "R %Q0.0"])
                native = Program(master, subroutines={63: SubroutineDefinition(
                    63, "NATIVE_OUTPUT_IMAGE", 2, [
                        ["LD %I0.2", "ENDC"],
                        ["LD %I0.1", "ST %Q0.0"],
                    ],
                )})
                path = self.folder / "native.smbp"
                write_project(native, TEMPLATE, path)
                original = load_project(path)
                expected = [7, 7, 4, 4, 4] if explicit_reset else [7, 7, 7, 7, 4]
                self.assertEqual(observe(original), expected)

                source = self.folder / "reconstructed.cpp"
                source.write_text(to_cpp(original))
                compile_result = compile_source(source)
                self.assertEqual(observe(compile_result), expected)
                init = compile_result.metadata["source_run_initialization"]
                self.assertEqual(init["outputs"], [])
                self.assertEqual(compile_result.metadata["io_lowering"]["run_initialization_outputs"], [])
                self.assertEqual(masks(output for output, _ in observe_native(
                    source, FRAMES, source_run_initialization=init,
                )), expected)
                generated = self.folder / "roundtrip.smbp"
                write_project(compile_result, TEMPLATE, generated)
                self.assertEqual(observe(load_project(generated)), expected)

    def test_ordinary_cpp_uses_its_declared_output_initialization(self):
        source = self.folder / "ordinary.cpp"
        source.write_text("""
#include <plc.hpp>

bool native_output_image = false;
void leaf() {
    if (plc::input(2)) return;
    plc::output(0, plc::input(1));
}
plc::Subroutine conditional{63, leaf, "ORDINARY_OUTPUT_IMAGE", 2};
void scan() {
    conditional.call(plc::input(0));
    plc::output(1, plc::output_state(0));
    plc::output(2, true);
}
""")
        compiled = compile_source(source)
        self.assertEqual(compiled.metadata["source_run_initialization"]["outputs"], [0, 1, 2])
        self.assertEqual(observe(compiled), [7, 7, 4, 4, 4])
