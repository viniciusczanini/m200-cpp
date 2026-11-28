"""Verify the native two-branch prefix and private acceptance mask rewrite."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

from m200.boolean_graph import or_mask
from m200.bits import memory_bits_used
from m200.frontend import compile_source
from m200.il import Machine
from m200.lower import Lowerer
from m200.model import CompileError, Program
from m200.project import load_project, write_project
from m200.reverse import to_cpp
from m200.scalar_numeric import Indeterminate
from m200.series_proof import Proof, prove_series


FIXTURES = Path(__file__).parent / "fixtures"
TEMPLATE = FIXTURES / "official_tm200ce40t_timer_10ms.smbp"
EDITOR_SAVED = FIXTURES / "official_tm200ce40t_or_series_mask.smbp"
MASK_RUNG = ["LD %M0", "OR %M1", "AND %M2", "ST %M0"]


class NativeOrMaskTests(unittest.TestCase):
    def test_decompiled_public_reads_fit_a_full_bit_bank(self):
        mask = ["LD %M12", "OR %M11", "AND %M19", "ST %Q0.7"]
        dormant_writes = [["LD 0", f"[%M{first}:16:=0]"] for first in range(0, 1024, 16)]
        native = Program([mask, *dormant_writes])
        output = Path(__file__).resolve().parents[1] / "output"
        output.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="full-public-or-mask-", dir=output) as root:
            folder = Path(root)
            source = folder / "reconstructed.cpp"
            reconstructed = to_cpp(native)
            source.write_text(reconstructed)
            try:
                compiled = compile_source(source)
            except CompileError as error:
                self.fail(f"native OR-mask needs no private storage: {error}")
            self.assertEqual(compiled.rungs[-65:], native.rungs)
            self.assertEqual(memory_bits_used(compiled), set(range(1024)))
            self.assertEqual(compiled.metadata["allocation"]["virtual_bits"], 0)
            self.assertEqual(compiled.metadata["native_public_or_mask_translation_validation"],
                             {"proved": 1, "rungs_removed": 2})
            original_lines = reconstructed.splitlines()
            origins = compiled.metadata["rung_origins"][-65]["instruction_origins"]
            self.assertEqual(len(origins), len(mask))
            self.assertTrue(all(origin["file"] == source.name for origin in origins))
            self.assertEqual([original_lines[origin["line"] - 1].strip() for origin in origins[:2]], [
                "accumulator = plc::read_m(12);",
                "accumulator = accumulator || plc::read_m(11);",
            ])
            exported = write_project(compiled, TEMPLATE, folder / "recompiled.smbp")
            self.assertEqual(exported.rungs[-65:], native.rungs)
            for program in (native, exported):
                machine = Machine(program)
                machine.write("%M12", True)
                machine.write("%M19", True)
                machine.indeterminate_bits["%M11"] = Indeterminate("poisoned alternate")
                self.assertTrue(machine.step({})[7])
                machine.write("%M12", False)
                machine.indeterminate_bits["%M19"] = Indeterminate("poisoned mask")
                with self.assertRaisesRegex(CompileError, "poisoned alternate"):
                    machine.step({})
                self.assertTrue(machine.outputs[7])

            def reject_mask(original, candidate, **scope):
                if candidate == [mask]:
                    return Proof("inconclusive", "test proof budget")
                return prove_series(original, candidate, **scope)

            with patch("m200.copy_fusion.prove_series", side_effect=reject_mask):
                with self.assertRaisesRegex(CompileError, "bit memory allocation does not fit"):
                    compile_source(source)

    def test_public_or_fusion_cannot_remove_a_snapshot_used_after_the_output(self):
        lower = Lowerer({7, 8, 9, *range(32, 48)})
        first, second = lower.bit(), lower.bit()
        lower.rung("LD %M7", f"ST {first}")
        lower.rung(f"LDN {first}", "ANDN %M8", f"ST {second}")
        lower.rung(f"LDN {second}", "AND %M9", "ST %Q0.0")
        lower.rung(f"LD {first}", "ST %Q0.1")
        lower.rung("LD 0", "[%M32:16:=0]")
        compiled = lower.storage.finalize(lower.program, lower.constants)
        self.assertFalse(any(or_mask(rung) for rung in compiled.rungs))
        machine = Machine(compiled)
        machine.write("%M7", True)
        self.assertEqual(machine.step({})[:2], [False, True])

    def test_editor_fixture_imports_the_independent_two_row_graph(self):
        origin = json.loads(EDITOR_SAVED.with_suffix(".provenance.json").read_text())
        self.assertEqual(hashlib.sha256(EDITOR_SAVED.read_bytes()).hexdigest(), origin["sha256"])
        project = load_project(EDITOR_SAVED)
        self.assertEqual(project.rungs[origin["rung_index"]], origin["rung"])
        machine = Machine(project)
        for mask, expected in enumerate((False, False, False, False, False, True, True, True)):
            inputs = {bit: bool(mask & (1 << bit)) for bit in range(3)}
            with self.subTest(mask=mask):
                self.assertEqual(machine.step(inputs)[0], expected)

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "changed.smbp"
            source = ElementTree.parse(EDITOR_SAVED)
            rung = list(source.iter("RungEntity"))[origin["rung_index"]]
            alternative, = [node for node in rung.iter("LadderEntity") if node.findtext("Row") == "1"]
            alternative.find("ChosenConnection").text = "Left, Right"
            source.write(path, encoding="utf-8")
            with self.assertRaisesRegex(CompileError, "IL and Ladder graphics do not agree"):
                load_project(path)

    def test_native_graph_preserves_aliased_destination(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "or-mask.smbp"
            result = write_project(Program([MASK_RUNG]), TEMPLATE, path)
            self.assertEqual(result.rungs, [MASK_RUNG])
            machine = Machine(load_project(path))
            for mask, expected in enumerate((False, False, False, False, False, True, True, True)):
                for bit in range(3):
                    machine.write(f"%M{bit}", bool(mask & (1 << bit)))
                with self.subTest(mask=mask):
                    machine.step()
                    self.assertEqual(machine.read("%M0", {}), expected)

    def test_rewrite_cannot_skip_an_observable_read_fault(self):
        original = [
            ["LDN %M0", "ANDN %M1", "STN %M3"],
            ["LD %M2", "AND %M3", "ST %M0"],
        ]
        scope = {"private_bits": ("%M3",), "dead_bits": ("%M3",)}
        self.assertEqual(prove_series(original, [MASK_RUNG], **scope).status, "disproved")
        self.assertEqual(prove_series(original, [MASK_RUNG], known_bits=("%M2",), **scope).status, "proved")

    def test_copy_fusion_keeps_the_native_parallel_graph_in_the_export(self):
        template = FIXTURES / "official_tm200ce40t_tm3dq16t.smbp"
        output = Path(__file__).resolve().parents[1] / "output"
        output.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="preserve-or-mask-", dir=output) as root:
            for capture, target in ((True, 15), (False, 31)):
                with self.subTest(capture=capture, target=target):
                    lower = Lowerer()
                    lower.program.tm3dq16t = True
                    left = lower.bit(persistent=not capture)
                    right = lower.bit(persistent=True)
                    enable = lower.bit(persistent=True)
                    scratch, result = lower.bit(), lower.bit()
                    for pin, cell in enumerate((left, right, enable)):
                        lower.rung(f"LD %I0.{pin}", f"ST {cell}")
                    lower.rung(f"LDN {left}", f"ANDN {right}", f"STN {scratch}")
                    lower.rung(f"LD {enable}", f"AND {scratch}", f"ST {result}")
                    lower.rung(f"LD {result}", f"ST %Q{target // 16}.15")
                    program = lower.storage.finalize(lower.program, lower.constants)
                    path = Path(root) / f"or-mask-{target}.smbp"
                    exported = write_project(program, template, path)
                    self.assertEqual(exported.rungs, program.rungs)
                    (native,) = (rung for rung in exported.rungs if or_mask(rung))
                    if target == 31:
                        self.assertTrue(native[-1].startswith("ST %M"))
                        self.assertEqual(exported.rungs[-1], ["LD " + native[-1][3:], "ST %Q1.15"])
                    else:
                        self.assertEqual(native[-1], "ST %Q0.15")
                    machine = Machine(exported)
                    for mask in range(8):
                        inputs = {pin: bool(mask & (1 << pin)) for pin in range(3)}
                        self.assertEqual(machine.step(inputs)[target], bool(mask & 3 and mask & 4))

    def test_interlock_rewrite_keeps_source_and_falls_back_on_inconclusive_proof(self):
        source = Path(__file__).parents[1] / "examples/compiler_reliability/interlock/interlock.cpp"
        program = compile_source(source)

        def selected(rung):
            return len(rung) == 4 and rung[1].startswith("OR %M") and rung[2].startswith("AND %M")

        matching = [i for i, rung in enumerate(program.rungs) if selected(rung)]
        self.assertEqual(len(matching), 1)
        self.assertEqual(program.metadata["rung_origins"][matching[0]],
                         {"file": "interlock.cpp", "line": 37, "column": 9})

        def reject_only_mask(original, candidate, **scope):
            if any(selected(rung) for rung in candidate):
                return Proof("inconclusive", "test budget")
            return prove_series(original, candidate, **scope)

        with patch("m200.copy_fusion.prove_series", side_effect=reject_only_mask):
            fallback = compile_source(source)
        self.assertFalse(any(selected(rung) for rung in fallback.rungs))
        self.assertEqual(len(fallback.rungs), len(program.rungs) + 1)
