"""Verify an actual decrease in the native configured WORD image."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from examples.compiler_reliability.compare_ladder import measure
from m200.cli import main
from m200.frontend import compile_source
from m200.il import validate_frames
from m200.model import Program
from m200.project import load_project, write_project
from m200.series_proof import Proof


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "examples/compiler_reliability/interlock/interlock.cpp"
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_timer_10ms.smbp"
PROOF = "native_word_compaction_translation_validation"


def isolated_template(destination):
    tree = ET.parse(TEMPLATE)
    tree.find(".//SerialLineConfiguration/Addressing").text = "MasterAddressing"
    tree.write(destination, encoding="utf-8", xml_declaration=True)
    return destination


class NativeWordCompactionTests(unittest.TestCase):
    def test_cli_reduces_the_contiguous_word_reserve_and_publishes_sources(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            template = isolated_template(root / "template.smbp")
            source = root / "contiguous.cpp"
            source.write_text(SOURCE.read_text().replace("#include <plc.hpp>",
                              "#include <plc.hpp>\nplc::WordMemory image{54};"))
            reports = {}
            for mode in ("default", "memory"):
                output = root / mode
                mode_args = () if mode == "default" else ("--optimize-smbp", "memory")
                stream, errors = io.StringIO(), io.StringIO()
                with redirect_stdout(stream), redirect_stderr(errors):
                    result = main(["compile", str(source), "--template", str(template), "-o", str(output), *mode_args])
                self.assertEqual(result, 0, errors.getvalue())
                reports[mode] = json.loads(stream.getvalue())
            counts = [ET.parse(root / mode / "program.smbp").findtext(
                ".//MemoryWordsMemoryAllocation/ForcedCount") for mode in reports]
            self.assertEqual(counts, ["56", "55"])
            checks = reports["memory"]["metadata"][PROOF]
            self.assertEqual((checks["proved"], checks["reservation_before"], checks["reservation_after"]), (2, 56, 55))
            self.assertTrue(checks["forward_commit_dispatch"])
            compact = load_project(root / "memory" / "program.smbp")
            self.assertTrue(any("[%MW50:=%MW50]" in rung for rung in compact.rungs))
            self.assertIn(["LDN %M0", "JMPC %L0"], compact.rungs)
            frames = validate_frames(json.loads(SOURCE.with_name("trace.json").read_text()))
            expected = json.loads(SOURCE.with_name("expected.json").read_text())
            metrics = [measure(root / mode / "program.smbp", frames, expected) for mode in reports]
            self.assertEqual([m["peak_executed_il"] for m in metrics], [67, 67])
            self.assertEqual([m["completed_mast_scan_il"]["structural_upper_bound"] for m in metrics], [67, 67])
            mapping = json.loads((root / "memory" / "source-map.json").read_text())["smbp"]["master"]["rungs"]
            self.assertEqual(len(mapping), len(compact.rungs))
            self.assertTrue(all(row["origins"] for row in mapping))

    def test_existing_memory_layout_stays_when_reservation_or_proof_cannot_improve(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            template = isolated_template(root / "template.smbp")
            source = root / "contiguous.cpp"
            source.write_text(SOURCE.read_text().replace("#include <plc.hpp>",
                              "#include <plc.hpp>\nplc::WordMemory image{54};"))
            contiguous = compile_source(source)
            ordinary = compile_source(SOURCE)
            path = root / "test.smbp"
            baseline = write_project(ordinary, template, path, optimization="memory")
            self.assertEqual(ET.parse(path).findtext(".//MemoryWordsMemoryAllocation/ForcedCount"), "54")
            self.assertEqual({address for address in baseline.symbols if address.startswith("%M")
                              and address[2:].isdigit()}, {"%M0", "%M1", "%M2"})
            self.assertNotIn(PROOF, baseline.metadata)

            networked = root / "networked.smbp"
            tree = ET.parse(template)
            tree.find(".//EthernetConfiguration/ModbusServerEnabled").text = "true"
            tree.write(networked, encoding="utf-8", xml_declaration=True)
            for exposed in (TEMPLATE, networked):
                result = write_project(contiguous, exposed, path, optimization="memory")
                self.assertNotIn(PROOF, result.metadata)
                self.assertEqual(ET.parse(path).findtext(".//MemoryWordsMemoryAllocation/ForcedCount"), "56")

            portable = Program.from_dict(contiguous.as_dict())
            self.assertFalse(portable._compiler_owned_words)
            self.assertFalse(portable._compiler_reserved_words)
            self.assertNotIn(PROOF, write_project(portable, template, path, optimization="memory").metadata)
            self.assertEqual(ET.parse(path).findtext(".//MemoryWordsMemoryAllocation/ForcedCount"), "56")

            with patch("m200.native_word_compaction.prove_series", return_value=Proof("inconclusive", "test budget")):
                failed = write_project(contiguous, template, path, optimization="memory")
            self.assertEqual(ET.parse(path).findtext(".//MemoryWordsMemoryAllocation/ForcedCount"), "56")
            self.assertEqual(failed.metadata[PROOF], {"inconclusive": 1, "first_inconclusive": "test budget"})
            self.assertEqual(failed.rungs[-1], ["LD %M2", "ST %Q0.5"])
