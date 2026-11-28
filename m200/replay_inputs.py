"""Snapshot the project inputs seen by both C++ compilation routes."""

import os
import shlex
import shutil
import subprocess
from pathlib import Path

from .clang_dependencies import depfile_flags, read_dependencies
from .frontend import FRONTEND_CLANG_OPTIONS, SDK
from .model import fail
from .native import NATIVE_CLANG_OPTIONS, native_source_prelude


def _compiler_dependencies(compiler, options, source, depfile, route):
    # Collect system-marked inputs too. An author can mark a dependency as
    # system via a pragma or CPLUS_INCLUDE_PATH; it still belongs to its project.
    flags = depfile_flags(depfile, include_system=True)
    try:
        result = subprocess.run([compiler, *options, *flags, str(source)],
                                capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        fail(f"Clang timed out collecting {route} replay dependencies")
    if result.returncode:
        fail(f"Clang could not collect {route} replay dependencies:\n{result.stderr}")
    return read_dependencies(depfile)


def _toolchain_paths(compiler, source):
    try:
        result = subprocess.run([compiler, *FRONTEND_CLANG_OPTIONS, "-###", str(source)],
                                capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        fail("Clang timed out identifying the replay toolchain")
    if result.returncode:
        fail("Clang could not identify the replay toolchain:\n" + result.stderr)
    roots = {SDK.resolve()}
    files = set()
    for line in result.stderr.splitlines():
        if '"-cc1"' not in line:
            continue
        arguments = shlex.split(line)
        # These are Clang's installed search paths. User-supplied -isystem
        # and -cxx-isystem directories are deliberately outside this set.
        for flag, value in zip(arguments, arguments[1:]):
            if flag in ("-resource-dir", "-internal-isystem", "-internal-externc-isystem"):
                roots.add(Path(value).resolve())
            elif flag == "-isysroot":
                files.add((Path(value) / "SDKSettings.json").resolve())
    return roots, files


def _dependency_graphs(compiler, source, root, scratch, toolchain):
    scratch.mkdir()
    harness = scratch / "harness.cpp"
    harness.write_text(native_source_prelude(source))
    frontend = _compiler_dependencies(
        compiler, FRONTEND_CLANG_OPTIONS, source, scratch / "frontend.d", "frontend",
    )
    native = _compiler_dependencies(
        compiler, (*NATIVE_CLANG_OPTIONS, "-fsyntax-only"), harness, scratch / "native.d", "native",
    )
    toolchain_roots, toolchain_files = toolchain
    graphs = []
    for paths in (frontend, native):
        local = set()
        directories = set()
        for path in paths:
            absolute = Path(os.path.abspath(path))
            physical = path.resolve(strict=True)
            if (absolute == harness or physical in toolchain_files
                    or any(physical.is_relative_to(directory) for directory in toolchain_roots)):
                continue
            if not absolute.is_relative_to(root) or not physical.is_relative_to(root):
                fail(f"replay dependency {path} is outside the source root {root}")
            # Flattening an alias could change Clang's include identity.
            if absolute != physical or not physical.is_file():
                fail(f"replay dependency {path} must be a regular file at its path within the source root")
            local.add(absolute.relative_to(root))
            if ".." in path.parts:
                # An include such as empty/../control.hpp needs the directory
                # it traverses even when no selected header lives in it.
                for parent in path.absolute().parents:
                    normalized = Path(os.path.abspath(parent))
                    if normalized.is_relative_to(root):
                        directories.add(normalized.relative_to(root))
        graphs.append((frozenset(local), frozenset(directories)))
    return tuple(graphs)


def snapshot_source(source, destination, scratch, *, source_root=None):
    """Copy both discovered dependency graphs and verify them after relocation."""
    source = Path(source).resolve(strict=True)
    root = source.parent if source_root is None else Path(source_root).resolve(strict=True)
    if not root.is_dir() or not source.is_relative_to(root):
        fail(f"replay source {source} is outside the source root {root}")
    destination = destination.resolve()
    scratch = scratch.resolve()
    compiler = os.environ.get("M200_CLANG") or shutil.which("clang++")
    if not compiler:
        fail("clang++ was not found; set M200_CLANG")
    toolchain = _toolchain_paths(compiler, source)
    graphs = _dependency_graphs(compiler, source, root, scratch / "original", toolchain)
    source_relative = source.relative_to(root)
    files = {source_relative}
    for dependencies, directories in graphs:
        files.update(dependencies)
        for directory in directories:
            (destination / directory).mkdir(parents=True, exist_ok=True)
    identities = {}
    for relative in sorted(files):
        original = root / relative
        if original.resolve(strict=True) != original or not original.is_file():
            fail(f"replay dependency {relative} changed while collecting the source input")
        metadata = original.stat()
        identity = metadata.st_dev, metadata.st_ino
        if identity in identities:
            fail(f"replay dependency {relative} shares a hardlink with {identities[identity]} in the source root")
        identities[identity] = relative
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, target)
        if original.resolve(strict=True) != original:
            fail(f"replay dependency {relative} changed while copying the source input")
    staged_source = destination / source_relative
    staged = _dependency_graphs(compiler, staged_source, destination, scratch / "staged", toolchain)
    if staged != graphs:
        fail("Clang dependencies changed when relocating the replay source")
    return staged_source
