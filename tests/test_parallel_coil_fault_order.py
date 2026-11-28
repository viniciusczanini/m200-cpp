"""Observe coils before a guarded native signed-word read faults."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from m200.model import Program
from m200.project import write_project
from m200.series_proof import prove_series


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_memory.smbp"


class ParallelCoilFaultOrderTests(unittest.TestCase):
    def test_hoisted_signed_word_fault_skips_coils_with_equal_exit_image(self):
        prefix = [
            ["LD 0", "ST %M0"],
            ["LD 1", "ST %M2"],
            ["LD 1", "[%MW40:=-32768]"],
            ["LD 1", "[%MW40:=1 / 0]"],
        ]
        contacts = ["LD %I0.0", "AND %I0.1", "AND %I0.2"]
        original = [*prefix, [*contacts, "R %M0"], [*contacts, "S %M2"],
                    ["LD [%MW40<0]", "ST %Q0.3"]]
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="parallel-coil-fault-order-", dir=output) as directory:
            work = Path(directory)
            exported = write_project(Program(original), TEMPLATE, work / "parallel.smbp")
            coils, guarded_read = exported.rungs[-2:]
            self.assertEqual(coils, [*contacts, "R %M0", "S %M2"])
            self.assertEqual(guarded_read, ["LD [%MW40=%MW40]", "AND %MW40:X15", "ST %Q0.3"])
            self.assertEqual(prove_series(original, exported.rungs).status, "proved")

            moved = [*exported.rungs[:-2], guarded_read, coils]
            proof = prove_series(original, moved)
            self.assertEqual((proof.status, proof.reason), ("disproved", "public write order changes"))
            record = {
                "original_rungs": original,
                "candidate_rungs": moved,
                "scope": {},
                "reason": proof.reason,
                "witness": proof.counterexample,
            }
            trace = work / "witness.json"
            trace.write_text(json.dumps(record))
            result = subprocess.run([str(ROOT / "m200c"), "replay-proof", str(trace)],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            replay = json.loads(result.stdout)
            self.assertEqual(replay["status"], "counterexample_reproduced")
            before, after = (replay["observations"][name] for name in ("original", "candidate"))
            for lane in (before, after):
                self.assertEqual(lane["fault"], "%MW40")
                self.assertEqual(lane["fault_origin"], "integer division by zero")
                self.assertEqual(lane["bits"], {"%M0": False, "%M2": True, "%Q0.3": False, "%S18": True})
                self.assertEqual(lane["raw_words"], {"%MW40": -32768})
                self.assertEqual(lane["word_masks"], {"%MW40": 65535})
            initial_writes = [
                ["%M0", False], ["%M2", True], ["%MW40", -32768, 0, None],
                ["%S18", True], ["%MW40", -32768, 65535, "integer division by zero"],
            ]
            self.assertEqual(before["writes"], [*initial_writes, ["%M0", False], ["%M2", True]])
            self.assertEqual(after["writes"], initial_writes)

            record["reason"] = "final bit image changes"
            trace.write_text(json.dumps(record))
            altered = subprocess.run([str(ROOT / "m200c"), "replay-proof", str(trace)],
                                     capture_output=True, text=True, timeout=30)
            self.assertEqual(altered.returncode, 1, altered.stderr or altered.stdout)
            mismatch = json.loads(altered.stdout)
            self.assertEqual(mismatch["status"], "counterexample_mismatch")
            self.assertEqual(replay["observed_differences"], ["public write order changes"])
            self.assertEqual(mismatch["observed_differences"], replay["observed_differences"])
            self.assertEqual(mismatch["mismatches"]["reason"], {
                "recorded": "final bit image changes",
                "observed": ["public write order changes"],
            })
