"""Observe a compiler-owned counter across restart and an unknown raw copy."""

from copy import deepcopy
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest

from m200.cli import report
from m200.frontend import compile_source
from m200.il import Machine
from m200.model import CompileError
from m200.project import write_project


ROOT = Path(__file__).resolve().parents[1]
CLI = str(ROOT / "m200c")
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_memory.smbp"
COUNTER = """#include <plc.hpp>
plc::i16 count = 32767;
void scan() {
    plc::clear_arithmetic_error();
    if (plc::input(0)) count = plc::add_i16(count, 1);
    plc::write_word(100, count);
    plc::output(0, plc::system(18));
    plc::output(1, plc::system(1));
    plc::output(2, plc::system(13));
}
"""
POISON = """#include <plc.hpp>
plc::i16 count = 32767;
void scan() {
    if (plc::input(1)) {
        plc::i16 divisor = 1;
        if (plc::input(2)) divisor = 0;
        plc::write_word(101, plc::div_i16(4660, divisor));
        count = plc::read_word(101);
    }
    plc::clear_arithmetic_error();
    if (plc::input(0)) count = plc::add_i16(count, 1);
    plc::write_word(100, count);
    plc::output(0, count < 0);
}
"""


class OwnerCounterFusionTests(unittest.TestCase):
    def setUp(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        work = TemporaryDirectory(prefix="owned-counter-", dir=output)
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.source = self.work / "counter.cpp"

    def run_cli(self, arguments, **options):
        return subprocess.run([CLI, *map(str, arguments)], capture_output=True,
                              text=True, timeout=30, **options)

    def write_json(self, filename, value):
        path = self.work / filename
        path.write_text(json.dumps(value))
        return path

    def test_counter_drops_one_word_and_retains_known_lifecycle_values(self):
        self.source.write_text(COUNTER)
        baseline = compile_source(self.source, optimize=False)
        optimized = compile_source(self.source)
        trace = self.write_json("trace.json", [
            {"dt_ms": 0},
            {"dt_ms": 1, "inputs": {"0": True}},
            {"dt_ms": 0, "timer_event": "power_off", "inputs": {"0": True}},
            {"dt_ms": 0, "timer_event": "retained_power_return", "inputs": {"0": True}},
            {"dt_ms": 1, "inputs": {"0": True}},
            {"dt_ms": 0, "timer_event": "stop", "inputs": {"0": True}},
            {"dt_ms": 0, "timer_event": "run"},
            {"dt_ms": 0, "inputs": {"0": True}},
        ])
        expected = self.write_json("expected.json", [
            {"label": label, "mask": mask, "words": {"100": counter}}
            for label, mask, counter in (
                ("cold-start-initializer", 4, 32767),
                ("positive-signed-overflow", 1, -32768),
                ("offline-retains-overflow-image", 1, -32768),
                ("retained-return-increments-without-initializer", 2, -32767),
                ("second-increment-clears-warm-flag", 0, -32766),
                ("stop-suppresses-held-increment", 0, -32766),
                ("ordinary-run-restores-declared-initializer", 4, 32767),
                ("overflow-after-run", 1, -32768),
            )
        ])
        result = self.run_cli([
            "check", self.source, "--template", TEMPLATE, "--trace", trace, "--expect", expected,
            "--compare-unoptimized", "--compare-unshared",
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        observed = json.loads(result.stdout)
        self.assertEqual(observed["frames"], 8)
        self.assertTrue(observed["expected_trace"])
        self.assertTrue(observed["frontend_optimization_comparison"])
        self.assertTrue(observed["temporary_allocation_comparison"]["smbp_checked"])

        self.assertEqual(report(baseline)["resources"]["memory_words"], 3)
        self.assertEqual(report(optimized)["resources"]["memory_words"], 2)
        self.assertEqual(optimized.metadata["owned_counter_translation_validation"]["proved"], 1)
        self.assertIn(["LD %I0.0", "[%MW0:=%MW0 + 1]"], optimized.rungs)

    def test_all_update_sites_share_one_owned_counter_across_scans(self):
        self.source.write_text(COUNTER.replace("    plc::write_word(100, count);", """    if (plc::input(1)) count = plc::sub_i16(count, 2);
    plc::write_word(100, count);"""))
        updated = compile_source(self.source)
        self.assertEqual(report(updated)["resources"]["memory_words"], 2)
        self.assertEqual(updated.metadata["owned_counter_translation_validation"]["proved"], 2)
        self.assertIn(["LD %I0.0", "[%MW0:=%MW0 + 1]"], updated.rungs)
        self.assertIn(["LD %I0.1", "[%MW0:=%MW0 - 2]"], updated.rungs)
        states = ((32767, False), (32766, True), (32765, False))
        for version in (updated, compile_source(self.source, optimize=False)):
            machine = Machine(version, warm_start_model=True)
            actual = []
            for inputs in ({}, {0: True, 1: True}, {0: True, 1: True}):
                output = machine.step(inputs)
                actual.append((machine.words[100], output[0]))
            self.assertEqual(tuple(actual), states)

    def test_public_unknown_copy_prevents_owner_in_place_increment(self):
        self.source.write_text(POISON)
        baseline = compile_source(self.source, optimize=False)
        optimized = compile_source(self.source)
        self.assertEqual(optimized.metadata.get("owned_counter_translation_validation", {}).get("proved", 0), 0)
        inputs = [{1: True}, {0: True}, {0: True, 1: True, 2: True}]

        for program in (baseline, optimized):
            machine = Machine(program)
            machine.step(inputs[0])
            self.assertEqual(machine.words[100:102], [4660, 4660])
            machine.step(inputs[1])
            self.assertEqual(machine.words[100:102], [4661, 4660])
            with self.assertRaisesRegex(CompileError, "integer division by zero"):
                machine.step(inputs[2])
            self.assertEqual(machine.words[100:102], [4661, 4660])
            self.assertEqual(machine.indeterminate.words[100], (65535, "integer division by zero"))
            self.assertFalse(machine.arithmetic.overflow)

        mutant = deepcopy(optimized)
        mutant.metadata.pop("rung_origins", None)
        for index, rung in enumerate(mutant.rungs):
            addition = rung[-1]
            match = re.fullmatch(r"\[(%MW\d+):=(%MW\d+) \+ 1\]", addition)
            if match:
                break
        else:
            self.fail("expected an increment with a separate scratch word")
        scratch, counter = match.groups()
        self.assertNotEqual(scratch, counter)
        guard = rung[0]
        self.assertEqual(mutant.rungs[index:index + 2],
                         [[guard, addition], [guard, f"[{counter}:={scratch}]"]])
        mutant.rungs[index:index + 2] = [[guard, f"[{counter}:={counter} + 1]"]]
        reference = self.work / "unsafe-in-place.smbp"
        write_project(mutant, TEMPLATE, reference)
        machine = Machine(mutant)
        for frame in inputs[:2]:
            machine.step(frame)
        with self.assertRaisesRegex(CompileError, "integer division by zero"):
            machine.step(inputs[2])
        self.assertEqual(machine.words[100:102], [4660, 4660])
        self.assertEqual(machine.indeterminate.words[100], (65535, "integer division by zero"))

        trace = self.write_json("trace.json", [{"dt_ms": 0, "inputs": row} for row in inputs])
        replay = self.work / "replay"
        result = self.run_cli([
            "check", self.source, "--template", TEMPLATE, "--reference", reference,
            "--trace", trace, "--watch-word", 100, "--watch-word", 101, "--save-counterexample", replay,
        ])
        self.assertEqual(result.returncode, 1, result.stderr)
        saved = json.loads((replay / "replay.json").read_text())
        self.assertEqual(saved["first_failing_scan"], 3)
        self.assertIn("failed with different diagnostics or partial effects", saved["diagnostic"])
        routes = saved["scan_observations"]["routes"]
        for route, raw in (("generated IL", 4661), ("reference SMBP", 4660)):
            self.assertEqual(routes[route]["status"], "failed")
            self.assertEqual(routes[route]["words"]["%MW100"],
                             {"raw": raw, "signed": None, "unknown_mask": 65535})
        for path in (self.source, trace, reference):
            path.unlink()
        repeated = self.run_cli(saved["argv"], cwd=replay)
        self.assertEqual(repeated.returncode, 1, repeated.stderr)
        self.assertEqual(repeated.stderr.strip(), saved["diagnostic"])
