import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from xml.etree import ElementTree as ET

from m200.il import Machine
from m200.model import CompileError, Program
from m200.project import load_project, write_project


FIXTURE = Path(__file__).parent / "fixtures/official_tm200ce40t_parallel_coils.smbp"
TEMPLATE = FIXTURE.with_name("official_tm200ce40t_memory.smbp")


class NativeParallelCoilsTests(unittest.TestCase):
    def test_exact_editor_graph_imports_and_preserves_order_even_with_an_aliased_destination(self):
        provenance = json.loads(FIXTURE.with_suffix(".provenance.json").read_text())
        self.assertEqual(hashlib.sha256(FIXTURE.read_bytes()).hexdigest(), provenance["sha256"])
        program = load_project(FIXTURE)
        self.assertIn(provenance["rung"], program.rungs)
        self.assertIn(["LD %M3", "MPS", "R %M0", "MPP", "S %M2"], program.rungs)
        self.assertIn(["LD %M4", "MPS", "R %M4", "MPP", "S %M4"], program.rungs)
        vm = Machine(program)
        result = []
        for mask in (0, 2, 3, 7, 5, 4, 6, 2, 0):
            inputs = {bit: bool(mask & (1 << bit)) for bit in range(3)}
            result.append(sum(state << bit for bit, state in enumerate(vm.step(inputs))))
        self.assertEqual(result, [0, 5, 54, 58, 58, 10, 5, 5, 0])

    def test_qualified_fusion_exports_the_editor_branch_and_refuses_a_graph_mismatch(self):
        guard = ["LD %M3", "AND %I0.1", "AND %I0.2"]
        original = Program([[*guard, "R %M10"], [*guard, "S %M12"]])
        with TemporaryDirectory() as folder:
            path = Path(folder) / "parallel.smbp"
            fused = write_project(original, TEMPLATE, path)
            self.assertEqual(fused.rungs, [[*guard, "R %M10", "S %M12"]])
            self.assertEqual(sum(map(len, original.rungs)), 8)
            self.assertEqual(sum(map(len, fused.rungs)), 5)
            project = ET.parse(path)
            reset, = [element for element in project.iter("LadderEntity")
                      if element.findtext("ElementType") == "ResetCoil"]
            reset.find("Row").text = "1"
            project.write(path)
            with self.assertRaisesRegex(CompileError, "IL and Ladder graphics do not agree"):
                load_project(path)

    def test_fused_rung_keeps_leaf_locations_from_already_mapped_rungs(self):
        guard = ["LD %M3", "AND %I0.1", "AND %I0.2"]
        rows = [[*guard, "R %M10"], [*guard, "S %M12"]]
        origins = [
            {"file": "logic.cpp", "line": 10,
             "instruction_origins": [{"line": line} for line in (10, 11, 12, 13)]},
            {"file": "logic.cpp", "line": 20,
             "coalesced_origins": [{"line": 20}, {"line": 21}]},
        ]
        with TemporaryDirectory() as folder:
            out = Path(folder) / "origins.smbp"
            source_map = {}
            result = write_project(Program(rows, metadata={"rung_origins": origins}),
                                   TEMPLATE, out, source_mapping=source_map)
            self.assertEqual(len(result.rungs), 1)
            rendered, = source_map["master"]["rungs"]
            self.assertEqual({entry["line"] for entry in rendered["origins"]},
                             {10, 11, 12, 13, 20, 21})

            oversized = [
                {"coalesced_origins": [{"file": "logic.cpp", "line": line} for line in range(start, start + 9)]}
                for start in (1, 10)
            ]
            result = write_project(Program(rows, metadata={"rung_origins": oversized}), TEMPLATE, out)
            self.assertEqual(result.rungs, rows)
