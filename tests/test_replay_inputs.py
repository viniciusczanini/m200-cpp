"""Check that capturing C++ dependencies preserves quoted include semantics."""

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "m200c"


class ReplayInputTests(unittest.TestCase):
    def setUp(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        temporary = TemporaryDirectory(prefix="replay-inputs-", dir=output)
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.project = self.work / "original"
        self.project.mkdir()
        self.source = self.project / "app.cpp"
        self.trace = self.work / "trace.json"
        self.trace.write_text("[{}]\n")
        self.expected = self.work / "expected.json"
        self.replay = self.work / "saved"

    def run_cli(self, arguments, **options):
        return subprocess.run([str(CLI), *map(str, arguments)], capture_output=True,
                              text=True, timeout=30, **options)

    def check(self, *, save=False):
        args = ["check", self.source, "--trace", self.trace, "--expect", self.expected]
        if save:
            args.extend(["--save-counterexample", self.replay])
        return self.run_cli(args)

    def write_source(self, includes):
        self.source.write_text("#include <plc.hpp>\n" + includes
                               + "void scan(){plc::output(0,OUTPUT_ENABLED);}\n")

    def test_recorder_rejects_hardlinks_that_share_pragma_once_identity(self):
        first = self.project / "first.hpp"
        first.write_text(
            "#pragma once\n"
            "#ifdef OUTPUT_ENABLED\n"
            "#undef OUTPUT_ENABLED\n"
            "#define OUTPUT_ENABLED false\n"
            "#else\n"
            "#define OUTPUT_ENABLED true\n"
            "#endif\n"
        )
        second = self.project / "second.hpp"
        os.link(first, second)
        self.assertTrue(first.samefile(second))
        self.write_source('#include "first.hpp"\n#include "second.hpp"\n')
        self.expected.write_text('[{"mask": 1}]\n')

        original = self.check()
        self.assertEqual(original.returncode, 0, original.stderr)
        recorded = self.check(save=True)
        self.assertEqual(recorded.returncode, 1, recorded.stderr)
        self.assertRegex(recorded.stderr, r"(?i)hard[ -]?link")
        self.assertFalse(self.replay.exists())
        self.assertTrue(first.samefile(second))

    def test_quoted_include_through_empty_directory_replays_after_source_removal(self):
        (self.project / "empty").mkdir()
        (self.project / "foo.hpp").write_text("#define OUTPUT_ENABLED true\n")
        self.write_source('#include "empty/../foo.hpp"\n')
        self.expected.write_text('[{"mask": 0}]\n')

        original = self.check()
        self.assertEqual(original.returncode, 1, original.stderr)
        self.assertIn("scan 1 %Q0.0: expected trace=False, original C++=True", original.stderr)
        recorded = self.check(save=True)
        self.assertEqual(recorded.returncode, 1, recorded.stderr)
        self.assertTrue((self.replay / "replay.json").is_file(), recorded.stderr)
        replay = json.loads((self.replay / "replay.json").read_text())
        self.assertEqual(replay["diagnostic"], original.stderr.strip())
        self.assertTrue((self.replay / "source" / "empty").is_dir())
        self.assertIn("source/foo.hpp", replay["sha256"])

        shutil.rmtree(self.project)
        repeated = self.run_cli(replay["argv"], cwd=self.replay)
        self.assertEqual(repeated.returncode, 1, repeated.stderr)
        self.assertEqual(repeated.stderr.strip(), replay["diagnostic"])
