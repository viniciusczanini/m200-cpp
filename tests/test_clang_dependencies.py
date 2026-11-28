"""Check Clang's single-rule Make depfile as emitted by the installed compiler."""

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from m200.clang_dependencies import depfile_flags, read_dependencies


ROOT = Path(__file__).resolve().parents[1]


class ClangDependencyTests(unittest.TestCase):
    def setUp(self):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        temporary = TemporaryDirectory(prefix="clang-dependencies-", dir=output)
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.depfile = self.work / "dependency list.d"

    def test_decodes_clang_make_whitespace_escapes_and_literal_backslashes(self):
        self.depfile.write_bytes((
            rb"m200-replay: source\ file.cpp a\#b.hpp price$$x.hpp dir\lone.hpp "
            rb"escaped\\slash.hpp ends\\ next.hpp slash\\\ space.hpp " + b"\\\r\n"
            + rb"  /sdk path:literal.hpp escaped\#\ dollar$$.hpp" + b"\r\n"
        ))
        self.assertEqual(read_dependencies(self.depfile), (
            Path("source file.cpp"), Path("a#b.hpp"), Path("price$x.hpp"), Path(r"dir\lone.hpp"),
            Path(r"escaped\slash.hpp"), Path("ends\\"), Path("next.hpp"), Path(r"slash\ space.hpp"),
            Path("/sdk"), Path("path:literal.hpp"), Path("escaped# dollar$.hpp"),
        ))

    def test_rejects_wrong_empty_or_extra_rules_and_unescaped_make_syntax(self):
        for raw in (
            b"other-target: source.cpp\n",
            b"m200-replay: \n",
            b"m200-replay: source.cpp\nother-target: extra.h\n",
            b"m200-replay: source.cpp $(UNTRACKED)\n",
            b"m200-replay: source#tail.cpp\n",
        ):
            with self.subTest(raw=raw):
                self.depfile.write_bytes(raw)
                with self.assertRaises(ValueError):
                    read_dependencies(self.depfile)

    def test_installed_clang_reports_the_source_and_transitive_escaped_headers(self):
        header = self.work / "include directory #$"
        header.mkdir()
        (header / "outer #$.hpp").write_text('#include "inner #$.hpp"\n')
        (header / "inner #$.hpp").write_text("constexpr int value = 7;\n")
        source = self.work / "source #$.cpp"
        source.write_text('#include "outer #$.hpp"\nstatic_assert(value == 7);\n')
        compiler = os.environ.get("M200_CLANG") or shutil.which("clang++")
        self.assertIsNotNone(compiler, "clang++ is required")
        result = subprocess.run([
            compiler, "-std=c++17", "-I", str(header), "-fsyntax-only",
            *depfile_flags(self.depfile), source.name,
        ], cwd=self.work, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        dependencies = read_dependencies(self.depfile)
        self.assertTrue(set(dependencies) >= {
            Path(source.name), header / "outer #$.hpp", header / "inner #$.hpp",
        }, dependencies)
        for path in dependencies:
            self.assertTrue((self.work / path).is_file(), path)
