"""Keep referenced cells distinct from the SMBP allocation and address range."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from xml.etree import ElementTree as ET

from examples.compiler_reliability.compare_ladder import ROOT, TEMPLATE, measure
from m200.model import Program
from m200.project import write_project


class LadderBenchmarkMemoryTests(unittest.TestCase):
    def test_metrics_use_exact_smbp_configuration_and_highest_referenced_cell(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=output) as workspace:
            path = Path(workspace) / "sparse.smbp"
            for word, bit in ((0, 0), (74, 31)):
                with self.subTest(word=word, bit=bit):
                    program = Program(rungs=[["LD 1", f"[%MD{word}:=1]"], ["LD 1", f"ST %M{bit}"]])
                    write_project(program, TEMPLATE, path)
                    tree = ET.parse(path)
                    tree.find("SoftwareConfiguration/MemoryWordsMemoryAllocation/ForcedCount").text = "100"
                    tree.write(path, encoding="utf-8", xml_declaration=True)

                    result = measure(path, [], [])
                    self.assertEqual((result["memory_words"], result["memory_bits"]), (2, 1))
                    self.assertEqual(result["memory_allocation"], {
                        "words": {
                            "allocation_mode": "Manual",
                            "configured_count": 100,
                            "highest_referenced_address": word + 1,
                        },
                        "bits": {
                            "allocation_mode": "Automatic",
                            "configured_count": None,
                            "highest_referenced_address": bit,
                        },
                    })
