from contextlib import ExitStack
import errno
import hashlib
import json
import os
from pathlib import Path
from select import select
import shutil
import signal
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from m200.cli import build_artifacts, read_program
from m200 import build_output
from m200.frontend import compile_source
from m200.model import CompileError
from m200.project import read_template
from m200.reverse import to_cpp


TEMPLATE = Path(__file__).resolve().parent / "fixtures/official_tm200ce40t_memory.smbp"


class AtomicBuildOutputTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.out = self.root / "build"
        self.template = read_template(TEMPLATE)
        self.sources = [self.root / filename for filename in ("old.cpp", "new.cpp")]
        for index, source in enumerate(self.sources):
            source.write_text(
                "#include <plc.hpp>\n"
                f"void scan(){{plc::output(0,plc::input({index}));}}\n"
            )
        self.old, self.new = (compile_source(source) for source in self.sources)

    def snapshot(self, directory):
        files = {path.name: path.read_bytes() for path in directory.iterdir()}
        report = json.loads(files.pop("report.json"))
        self.assertEqual(
            {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
            report["artifacts"],
        )
        self.assertIs(report["project_generated"], "program.smbp" in files)
        return report

    def assert_snapshot_fd(self, fd, report):
        self.assertEqual(set(os.listdir(fd)), {*report["artifacts"], "report.json"})
        with os.fdopen(os.open("report.json", os.O_RDONLY, dir_fd=fd), "rb") as manifest:
            self.assertEqual(json.load(manifest), report)
        for name, digest in report["artifacts"].items():
            with os.fdopen(os.open(name, os.O_RDONLY, dir_fd=fd), "rb") as artifact:
                self.assertEqual(hashlib.sha256(artifact.read()).hexdigest(), digest, name)

    def test_failed_activation_preserves_previous_build_and_allows_retry(self):
        build_artifacts(self.old, self.out, self.template)
        previous = self.snapshot(self.out)
        pinned = self.out.resolve(strict=True)
        unavailable = OSError(errno.ENOTSUP, "injected exchange unavailable")
        with patch.object(build_output, "_rename_publication_entry", side_effect=unavailable):
            with self.assertRaisesRegex(OSError, "injected exchange unavailable"):
                build_artifacts(self.new, self.out, self.template)
            fresh = self.root / "fresh"
            created = build_artifacts(self.new, fresh, self.template)
            self.assertEqual(self.snapshot(fresh), created)
        self.assertEqual(self.out.resolve(strict=True), pinned)
        self.assertEqual(list(pinned.parent.iterdir()), [pinned])
        self.assertEqual(self.snapshot(self.out), previous)
        current = build_artifacts(self.new, self.out, self.template)
        self.assertEqual(self.snapshot(self.out), current)
        self.assertNotEqual(previous["artifacts"], current["artifacts"])

    @unittest.skipUnless(sys.platform == "darwin" or sys.platform.startswith("linux"),
                         "test requires native rename exchange")
    def test_late_foreign_entry_survives_modern_activation_and_sigkill(self):
        script = r'''
import os
from pathlib import Path
import signal
import sys
from m200 import build_output
from m200.cli import main

mode = sys.argv.pop(1)
out = Path(sys.argv[-1])
rename, exchange = os.replace, build_output._rename_publication_entry
attempts = 0

def checkpoint(message):
    print(message, file=sys.stderr, flush=True)
    if sys.stdin.readline() != "continue\n":
        raise RuntimeError("missing test acknowledgement")

def at_switch(operation, source, destination, *args, **kwargs):
    global attempts
    if Path(destination) != out:
        return operation(source, destination, *args, **kwargs)
    attempts += 1
    if attempts == 1:
        checkpoint("before switch")
        result = operation(source, destination, *args, **kwargs)
        checkpoint("candidate visible")
        if mode == "after-exchange":
            os.kill(os.getpid(), signal.SIGKILL)
        return result
    if mode == "before-rollback":
        os.kill(os.getpid(), signal.SIGKILL)
    result = operation(source, destination, *args, **kwargs)
    if mode == "after-rollback":
        os.kill(os.getpid(), signal.SIGKILL)
    return result

os.replace = lambda *args, **kwargs: at_switch(rename, *args, **kwargs)
build_output._rename_publication_entry = lambda *args, **kwargs: at_switch(exchange, *args, **kwargs)
raise SystemExit(main(sys.argv[1:]))
'''

        def checkpoint(worker, message):
            self.assertTrue(select([worker.stderr], [], [], 30)[0], f"missing checkpoint {message}")
            self.assertEqual(worker.stderr.readline().strip(), message)

        for mode in ("normal", "after-exchange", "before-rollback", "after-rollback"):
            with self.subTest(mode=mode), ExitStack() as readers:
                out = self.root / mode
                saved = out.with_name(f"{mode}-saved")
                previous = build_artifacts(self.old, out, self.template)
                old_generation = out.resolve(strict=True)
                old_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
                readers.callback(os.close, old_fd)
                args = ["compile", str(self.sources[1]), "--template", str(TEMPLATE), "-o", str(out)]
                with subprocess.Popen(
                    [sys.executable, "-c", script, mode, *args], stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ) as worker:
                    try:
                        checkpoint(worker, "before switch")
                        out.rename(saved)
                        out.write_bytes(b"unrelated user data")
                        foreign = out.stat()
                        worker.stdin.write("continue\n")
                        worker.stdin.flush()
                        checkpoint(worker, "candidate visible")
                        candidate = out.resolve(strict=True)
                        visible = self.snapshot(candidate)
                        self.assertNotEqual(visible["artifacts"], previous["artifacts"])
                        fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
                        readers.callback(os.close, fd)
                        _, error = worker.communicate(input="continue\n", timeout=30)
                        self.assertEqual(worker.returncode, 1 if mode == "normal" else -signal.SIGKILL, error)
                        if mode == "normal":
                            self.assertIn("Previous destination restored", error)
                    finally:
                        if worker.poll() is None:
                            worker.kill()
                            worker.communicate(timeout=30)

                if mode in {"normal", "after-rollback"}:
                    self.assertTrue(os.path.samestat(out.lstat(), foreign))
                    self.assertEqual(out.read_bytes(), b"unrelated user data")
                    with self.assertRaisesRegex(CompileError, "output contains files not owned"):
                        build_artifacts(self.old, out, self.template)
                    out.rename(out.with_name(f"{mode}-foreign"))
                    saved.rename(out)
                else:
                    self.assertEqual(self.snapshot(out), visible)
                    retained, = (path for path in candidate.parent.iterdir()
                                 if os.path.samestat(path.lstat(), foreign))
                    self.assertEqual(retained.read_bytes(), b"unrelated user data")
                retry_command = [sys.executable, "-m", "m200", "compile", str(self.sources[0]),
                                 "--template", str(TEMPLATE), "-o", str(out)]
                retry = subprocess.run(retry_command, capture_output=True, text=True, timeout=30)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                current = json.loads(retry.stdout)
                self.assertEqual(self.snapshot(out), current)
                if mode in {"after-exchange", "before-rollback"}:
                    self.assertEqual(current, {**previous, "retained_output_entries": [str(retained)]})
                    self.assertIn(str(retained), retry.stderr)
                    metadata = retained.lstat()
                    self.assertTrue(os.path.samestat(metadata, foreign))
                    self.assertEqual((metadata.st_uid, metadata.st_gid, metadata.st_mode),
                                     (foreign.st_uid, foreign.st_gid, foreign.st_mode))
                    self.assertEqual(retained.read_bytes(), b"unrelated user data")
                else:
                    self.assertEqual(current, previous)
                    self.assertEqual(retry.stderr, "")
                if mode == "after-exchange":
                    read_end, write_end = os.pipe()
                    os.close(read_end)
                    try:
                        closed_stderr = subprocess.run(
                            retry_command, stdout=subprocess.PIPE, stderr=write_end, text=True, timeout=30,
                        )
                    finally:
                        os.close(write_end)
                    self.assertEqual(closed_stderr.returncode, 0)
                    self.assertEqual(json.loads(closed_stderr.stdout), current)
                    self.assertEqual(self.snapshot(out), current)
                self.assert_snapshot_fd(old_fd, previous)
                self.assert_snapshot_fd(fd, visible)
                self.assertEqual(self.snapshot(old_generation), previous)
                self.assertEqual(self.snapshot(candidate), visible)

    def test_restrictive_creation_mask_cannot_leave_an_inaccessible_public_parent(self):
        if os.geteuid() == 0:
            self.skipTest("root can traverse a directory without owner permissions")
        build_artifacts(self.old, self.out, self.template)
        previous = self.snapshot(self.out)
        cli = Path(__file__).resolve().parents[1] / "m200c"
        script = r'''
import os
from pathlib import Path
import signal
import sys
from m200.cli import main

os.umask(int(sys.argv[1], 8))
original = os.mkdir

def interrupt_after_public_parent(path, *args, **kwargs):
    result = original(path, *args, **kwargs)
    if Path(path).name == "client" and kwargs.get("dir_fd") is not None:
        os.kill(os.getpid(), signal.SIGKILL)
    return result

os.mkdir = interrupt_after_public_parent
raise SystemExit(main(sys.argv[2:]))
'''
        for mask in ("0477", "0777"):
            with self.subTest(mask=mask):
                ancestor = self.root / mask
                ancestor.mkdir()
                parent = ancestor / "client"
                destination = parent / "nested" / "build"
                command = ["compile", str(self.sources[1]), "--template", str(TEMPLATE),
                           "-o", str(destination)]
                result = subprocess.run([sys.executable, "-c", script, mask, *command],
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("file-creation mask", result.stderr)
                self.assertFalse(parent.exists())
                self.assertEqual(list(ancestor.iterdir()), [])
                self.assertEqual(self.snapshot(self.out), previous)
                retry = subprocess.run([str(cli), *command], capture_output=True, text=True, timeout=30)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertEqual(self.snapshot(destination), json.loads(retry.stdout))

    def test_nested_retry_removes_the_permission_probe_left_by_a_killed_writer(self):
        script = '''
import os
import signal
import sys
from m200.cli import main

phase = sys.argv.pop(1)
os.umask(0o477)
mkdir, symlink = os.mkdir, os.symlink

def interrupt_after_intent(target, marker, *args, **kwargs):
    result = symlink(target, marker, *args, **kwargs)
    if phase == "intent" and str(marker).startswith(".m200-probe-intent-"):
        os.kill(os.getpid(), signal.SIGKILL)
    return result

def interrupt_after_probe(name, *args, **kwargs):
    result = mkdir(name, *args, **kwargs)
    if phase == "probe" and str(name).startswith(".m200-permissions-"):
        os.kill(os.getpid(), signal.SIGKILL)
    return result

os.mkdir, os.symlink = interrupt_after_probe, interrupt_after_intent
raise SystemExit(main(sys.argv[1:]))
'''
        for phase in ("intent", "probe"):
            with self.subTest(phase=phase):
                parent = self.root / phase
                parent.mkdir()
                destination = parent / "client" / "nested" / "build"
                command = ["compile", str(self.sources[1]), "--template", str(TEMPLATE),
                           "-o", str(destination)]
                interrupted = subprocess.run(
                    [sys.executable, "-c", script, phase, *command],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(interrupted.returncode, -signal.SIGKILL, interrupted.stderr)
                marker, = parent.glob(".m200-probe-intent-*")
                nonce = marker.name.removeprefix(".m200-probe-intent-")
                probe = parent / f".m200-permissions-{nonce}"
                self.assertEqual(probe.is_dir(), phase == "probe")
                self.assertFalse(destination.parent.exists())
                unmarked = parent / (".m200-permissions-" + "0" * 32)
                unmarked.mkdir(mode=0o300)
                self.addCleanup(unmarked.chmod, 0o700)
                unrelated = parent / (".m200-permissions-" + "a" * 32)
                unrelated.write_text("keep this file")
                foreign_link = parent / (".m200-probe-intent-" + "a" * 32)
                foreign_link.symlink_to(unmarked.name)
                if os.chmod in os.supports_follow_symlinks:
                    os.chmod(foreign_link, 0o300, follow_symlinks=False)
                foreign_mode = foreign_link.lstat().st_mode

                retry = subprocess.run(
                    [sys.executable, "-m", "m200", *command],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertEqual(self.snapshot(destination), json.loads(retry.stdout))
                self.assertEqual(unrelated.read_text(), "keep this file")
                self.assertTrue(foreign_link.is_symlink())
                self.assertEqual(foreign_link.lstat().st_mode, foreign_mode)
                self.assertTrue(unmarked.is_dir())
                self.assertFalse(marker.is_symlink())
                self.assertFalse(probe.exists())

    def test_new_output_parent_uses_ordinary_bits_of_the_creation_mask(self):
        cli = Path(__file__).resolve().parents[1] / "m200c"
        launcher = "import os, sys; os.umask(int(sys.argv[1], 8)); os.execv(sys.argv[2], sys.argv[2:])"
        for mask, expected in (("01022", 0o755), ("04077", 0o700)):
            with self.subTest(mask=mask):
                destination = self.root / mask / "build"
                result = subprocess.run(
                    [sys.executable, "-c", launcher, mask, str(cli), "compile", str(self.sources[1]),
                     "--template", str(TEMPLATE), "-o", str(destination)],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(stat.S_IMODE(destination.parent.stat().st_mode), expected)
                self.assertEqual(self.snapshot(destination), json.loads(result.stdout))

    @unittest.skipUnless(sys.platform == "darwin" and os.geteuid() != 0,
                         "test requires macOS ACLs and a non-root writer")
    def test_mkdir_only_acl_recovers_a_probe_after_sigkill(self):
        parent = self.root / "mkdir-only"
        parent.mkdir()
        subprocess.run(["/bin/chmod", "+a", "everyone deny add_file,writeextattr", str(parent)],
                       capture_output=True, text=True, check=True)
        subprocess.run(
            ["/bin/chmod", "+a",
             "everyone allow list,search,add_file,add_subdirectory,delete_child,"
             "file_inherit,directory_inherit,only_inherit", str(parent)],
            capture_output=True, text=True, check=True,
        )
        with self.assertRaises(PermissionError):
            (parent / "denied").symlink_to("missing")
        unmarked = parent / (".m200-permissions-acl-" + "a" * 32)
        unmarked.mkdir(mode=0o300)
        original = unmarked.stat()
        unreadable = parent / (".m200-permissions-acl-" + "b" * 32)
        unreadable.mkdir(mode=0o300)
        self.addCleanup(unreadable.rmdir)
        subprocess.run(
            ["/bin/chmod", "+a#", "0", "everyone deny readattr,readsecurity", str(unreadable)],
            capture_output=True, text=True, check=True,
        )
        with self.assertRaises(PermissionError):
            unreadable.stat()
        destination = parent / "client" / "build"
        script = '''
import os
import signal
import sys
from m200 import build_output
from m200.cli import main

os.umask(0o477)
if sys.argv.pop(1) == "kill":
    create_probe = build_output._create_darwin_permission_probe

    def kill_after_creation(*args, **kwargs):
        create_probe(*args, **kwargs)
        os.kill(os.getpid(), signal.SIGKILL)

    build_output._create_darwin_permission_probe = kill_after_creation
raise SystemExit(main(sys.argv[1:]))
'''
        command = ["compile", str(self.sources[1]), "--template", str(TEMPLATE),
                   "-o", str(destination)]
        interrupted = subprocess.run(
            [sys.executable, "-c", script, "kill", *command],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(interrupted.returncode, -signal.SIGKILL, interrupted.stderr)
        probe, = set(parent.iterdir()) - {unmarked, unreadable}
        self.assertTrue(probe.is_dir())
        self.assertFalse(destination.parent.exists())

        retry = subprocess.run(
            [sys.executable, "-c", script, "run", *command],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.snapshot(destination), json.loads(retry.stdout))
        self.assertCountEqual(parent.iterdir(), [unmarked, unreadable, destination.parent])
        self.assertTrue(os.path.samestat(unmarked.stat(), original))
        self.assertEqual(unmarked.stat().st_mode, original.st_mode)
        self.assertEqual(stat.S_IMODE(destination.parent.stat().st_mode), 0o300)

    @unittest.skipUnless(sys.platform == "darwin", "test requires the Darwin probe path")
    def test_missing_native_acl_api_preserves_ambiguous_probes_and_allows_retry(self):
        unmarked = self.root / (".m200-permissions-acl-" + "a" * 32)
        unmarked.mkdir()
        identity = unmarked.stat()
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        with patch("ctypes.CDLL", return_value=object()), patch.object(
            build_output.os, "symlink", side_effect=PermissionError(errno.EACCES, "symlink denied"),
        ):
            build_output._discard_abandoned_permission_probes(fd)
            build_output._require_creatable_parent(0o477, fd)
        self.assertTrue(os.path.samestat(unmarked.stat(), identity))
        self.assertCountEqual(self.root.iterdir(), [unmarked, *self.sources])

    def test_rechecks_newly_existing_parents_after_waiting_for_the_lock(self):
        import fcntl

        script = '''
import errno
import fcntl
import os
from pathlib import Path
import sys
from m200 import build_output
from m200.cli import main

root = Path(sys.argv.pop(1))
flock, fsync = fcntl.flock, os.fsync
lock_directory = build_output._lock_directory
synced = set()

def wait_for_parent(fd, operation):
    if not os.path.samestat(os.fstat(fd), root.stat()):
        return flock(fd, operation)
    try:
        return flock(fd, operation | fcntl.LOCK_NB)
    except BlockingIOError:
        print("blocked", flush=True)
        return flock(fd, operation)

def cannot_read_unused_mask():
    raise OSError(errno.EIO, "creation mask queried after another writer supplied the parents")

def identity(fd):
    info = os.fstat(fd)
    return info.st_dev, info.st_ino

def record_sync(fd):
    fsync(fd)
    synced.add(identity(fd))

def require_parent_sync(path, locks, fcntl, *, dir_fd=None):
    if dir_fd is not None and identity(dir_fd) not in synced:
        raise OSError(errno.EIO, "existing parent entry was not synced before descending")
    return lock_directory(path, locks, fcntl, dir_fd=dir_fd)

fcntl.flock = wait_for_parent
os.fsync = record_sync
build_output._lock_directory = require_parent_sync
build_output._parent_creation_mask = cannot_read_unused_mask
raise SystemExit(main(sys.argv[1:]))
'''
        destination = self.root / "client" / "nested" / "build"
        with ExitStack() as stack:
            parent_lock = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, parent_lock)
            fcntl.flock(parent_lock, fcntl.LOCK_EX)
            worker = stack.enter_context(subprocess.Popen(
                [sys.executable, "-c", script, str(self.root), "compile", str(self.sources[1]),
                 "--template", str(TEMPLATE), "-o", str(destination)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
            stack.callback(lambda: worker.kill() if worker.poll() is None else None)
            self.assertTrue(select([worker.stdout], [], [], 30)[0], "worker never requested the parent lock")
            self.assertEqual(worker.stdout.readline().strip(), "blocked")
            destination.parent.mkdir(parents=True)
            parents = (destination.parent, destination.parent.parent)
            original = [path.stat() for path in parents]
            fcntl.flock(parent_lock, fcntl.LOCK_UN)
            stdout, stderr = worker.communicate(timeout=30)
        self.assertEqual(worker.returncode, 0, stderr)
        self.assertEqual(self.snapshot(destination), json.loads(stdout))
        for path, before in zip(parents, original):
            after = path.stat()
            self.assertTrue(os.path.samestat(after, before))
            self.assertEqual(after.st_mode, before.st_mode)

    def test_reader_can_finish_using_the_previous_generation(self):
        build_artifacts(self.old, self.out, self.template)
        pinned = self.out.resolve(strict=True)
        previous = self.snapshot(pinned)
        current = build_artifacts(self.new, self.out, self.template)
        self.assertNotEqual(self.out.resolve(strict=True), pinned)
        self.assertEqual(self.snapshot(pinned), previous)
        self.assertEqual(self.snapshot(self.out), current)

    def test_retry_preserves_manual_copy_with_staging_prefix(self):
        previous = build_artifacts(self.old, self.out, self.template)
        pinned = self.out.resolve(strict=True)
        copies = [pinned.parent / name for name in (
            "staging-audit-copy", "staging-20261128", "staging-20261126/artifacts"
        )]
        for copy in copies:
            shutil.copytree(pinned, copy)
        notes = pinned.parent / "staging-20261127" / "artifacts" / "notes.txt"
        notes.parent.mkdir(parents=True)
        notes.write_text("manual notes")
        nonce = "a" * 32
        abandoned = pinned.parent / f"staging-{nonce}"
        intent = pinned.parent / f"draft-intent-{nonce}"
        intent.symlink_to(abandoned.name, target_is_directory=True)
        draft = abandoned / "artifacts"
        draft.mkdir(parents=True)
        (draft / "program.il").write_text("interrupted draft")

        with ExitStack() as handles:
            descriptors = []
            for copy in copies:
                fd = os.open(copy, os.O_RDONLY | os.O_DIRECTORY)
                handles.callback(os.close, fd)
                self.assert_snapshot_fd(fd, previous)
                descriptors.append(fd)
            current = build_artifacts(self.new, self.out, self.template)
            self.assertEqual(self.snapshot(self.out), current)
            self.assertEqual(self.snapshot(pinned), previous)
            for copy, fd in zip(copies, descriptors):
                self.assert_snapshot_fd(fd, previous)
                self.assertTrue(os.path.samestat(copy.stat(), os.fstat(fd)))
            self.assertEqual(notes.read_text(), "manual notes")
            self.assertFalse(abandoned.exists())
            self.assertFalse(intent.is_symlink())

    def test_recovery_keeps_generation_named_by_an_older_ambiguous_marker(self):
        previous = build_artifacts(self.old, self.out, self.template)
        pinned = self.out.resolve(strict=True)
        generation_id = pinned.name.removeprefix("generation-")
        marker = pinned.parent / f"switch-{generation_id}"
        marker.symlink_to(pinned.relative_to(self.out.parent), target_is_directory=True)
        self.out.unlink()
        current = build_artifacts(self.new, self.out, self.template)
        self.assertEqual(self.snapshot(self.out), current)
        self.assertEqual(self.snapshot(pinned), previous)
        self.assertFalse(marker.is_symlink())

    def test_refuses_builds_nested_inside_managed_output_without_touching_it(self):
        previous = build_artifacts(self.old, self.out, self.template)
        pinned = self.out.resolve(strict=True)
        alias = self.root / "pinned-alias"
        alias.symlink_to(pinned, target_is_directory=True)
        for parent in (self.out, pinned, alias):
            with self.subTest(parent=parent):
                result = subprocess.run(
                    [sys.executable, "-m", "m200", "compile", str(self.sources[1]),
                     "-o", str(parent / "nested" / "build")],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(result.returncode, 1, result.stdout or result.stderr)
                self.assertIn("inside compiler managed build storage", result.stderr)
                self.assertFalse((pinned / "nested").exists())
                self.assertEqual(self.snapshot(pinned), previous)
        self.assertEqual(self.snapshot(self.out), previous)
        self.assertNotEqual(build_artifacts(self.new, self.out, self.template), previous)

    def test_refuses_nested_output_inside_legacy_build_before_migration(self):
        previous = build_artifacts(self.old, self.out, self.template)
        legacy = self.root / "legacy"
        shutil.copytree(self.out, legacy)
        result = subprocess.run(
            [sys.executable, "-m", "m200", "compile", str(self.sources[1]), "-o",
             str(legacy / "nested" / "candidate")], capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("inside an existing compiler build", result.stderr)
        self.assertFalse((legacy / "nested").exists())
        self.assertEqual(self.snapshot(legacy), previous)

    def test_interrupted_legacy_output_is_protected_until_its_artifacts_are_restored(self):
        if sys.platform != "darwin" and not sys.platform.startswith("linux"):
            self.skipTest("test requires a platform with an atomic rename exchange")
        previous = build_artifacts(self.old, self.out, self.template)
        for kind, manifest in (("missing", None), ("truncated", b'{"tool":')):
            with self.subTest(kind=kind):
                legacy = self.root / kind
                legacy.mkdir()
                for name in ("program.m200.json", "program.il"):
                    shutil.copyfile(self.out / name, legacy / name)
                if manifest is not None:
                    (legacy / "report.json").write_bytes(manifest)
                partial = {path.name: path.read_bytes() for path in legacy.iterdir()}

                child = subprocess.run(
                    [sys.executable, "-m", "m200", "compile", str(self.sources[1]),
                     "-o", str(legacy / "nested" / "candidate")],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(child.returncode, 1, child.stdout or child.stderr)
                self.assertIn("inside an existing compiler build", child.stderr)
                self.assertEqual({path.name: path.read_bytes() for path in legacy.iterdir()}, partial)

                for artifact in self.out.iterdir():
                    shutil.copyfile(artifact, legacy / artifact.name)
                current = build_artifacts(self.new, legacy, self.template)
                self.assertEqual(self.snapshot(legacy), current)
                preserved, = legacy.resolve().parent.glob("switch-*")
                self.assertEqual(self.snapshot(preserved), previous)

    def test_refuses_nested_output_after_killed_legacy_writer_publishes_only_report(self):
        build_artifacts(self.old, self.out, self.template)
        legacy, staging = self.root / "legacy", self.root / "legacy-staging"
        shutil.copytree(self.out, staging)
        manifest = (staging / "report.json").read_bytes()
        # Directory iteration can place the report first in the old writer's
        # sequence of independent artifact renames.
        writer = """
import os
from pathlib import Path
import signal
import sys

staging, legacy = map(Path, sys.argv[1:])
legacy.mkdir()
os.replace(staging / "report.json", legacy / "report.json")
os.kill(os.getpid(), signal.SIGKILL)
"""
        interrupted = subprocess.run(
            [sys.executable, "-c", writer, str(staging), str(legacy)],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(interrupted.returncode, -signal.SIGKILL, interrupted.stderr)
        self.assertEqual(list(legacy.iterdir()), [legacy / "report.json"])

        retry = subprocess.run(
            [sys.executable, "-m", "m200", "compile", str(self.sources[1]),
             "-o", str(legacy / "nested" / "candidate")],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(retry.returncode, 1, retry.stdout or retry.stderr)
        self.assertIn("inside an existing compiler build", retry.stderr)
        self.assertEqual(list(legacy.iterdir()), [legacy / "report.json"])
        self.assertEqual((legacy / "report.json").read_bytes(), manifest)

    def test_allows_nested_output_in_workspace_with_copied_artifacts(self):
        build_artifacts(self.old, self.out, self.template)
        workspace = self.root / "workspace"
        workspace.mkdir()
        shutil.copyfile(self.sources[0], workspace / "application.cpp")
        for name in ("program.m200.json", "program.il"):
            shutil.copyfile(self.out / name, workspace / name)

        nested = workspace / "build"
        current = build_artifacts(self.new, nested, self.template)
        self.assertEqual(self.snapshot(nested), current)

    def test_failed_first_build_has_no_active_output(self):
        def fail_smbp(*args, **kwargs):
            raise OSError("injected SMBP write failure")

        with patch("m200.cli.write_project", side_effect=fail_smbp):
            with self.assertRaisesRegex(OSError, "injected SMBP write failure"):
                build_artifacts(self.new, self.out, self.template)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.out.is_symlink())
        current = build_artifacts(self.new, self.out, self.template)
        self.assertEqual(self.snapshot(self.out), current)

    def test_nested_output_syncs_each_created_entry_before_descending(self):
        outer = self.root / "outer"
        inner = outer / "inner"
        out = inner / "build"
        fsync = os.fsync
        observed = {}

        def record_sync(fd):
            entry = os.fstat(fd)
            for parent, child, next_entry in ((self.root, outer, inner), (outer, inner, out)):
                if parent.is_dir() and os.path.samestat(entry, parent.stat()):
                    observed.setdefault(parent, (child.is_dir(), next_entry.exists()))
            fsync(fd)

        with patch("os.fsync", side_effect=record_sync):
            current = build_artifacts(self.new, out, self.template)
        self.assertEqual(observed, {self.root: (True, False), outer: (True, False)})
        self.assertEqual(self.snapshot(out), current)

    def test_failed_ancestor_sync_leaves_no_publication_and_accepts_retry(self):
        outer = self.root / "outer"
        inner = outer / "inner"
        out = inner / "build"
        fsync = os.fsync

        def fail_ancestor_sync(fd):
            if inner.is_dir() and os.path.samestat(os.fstat(fd), outer.stat()):
                raise OSError("injected ancestor sync failure")
            fsync(fd)

        with patch("os.fsync", side_effect=fail_ancestor_sync):
            for attempt in ("create", "retry"):
                with self.subTest(attempt=attempt):
                    with self.assertRaisesRegex(OSError, "injected ancestor sync failure"):
                        build_artifacts(self.new, out, self.template)
                    self.assertTrue(inner.is_dir())
                    self.assertFalse(out.exists())
                    self.assertFalse(out.is_symlink())
                    self.assertFalse((inner / ".m200-builds").exists())
        current = build_artifacts(self.new, out, self.template)
        self.assertEqual(self.snapshot(out), current)

    def test_first_build_accepts_existing_search_only_ancestor(self):
        ancestor = self.root / "search-only"
        out = ancestor / "existing" / "build"
        out.parent.mkdir(parents=True)
        ancestor.chmod(0o100)
        try:
            current = build_artifacts(self.new, out, self.template)
            self.assertEqual(self.snapshot(out), current)
        finally:
            ancestor.chmod(0o700)

    def test_rebuild_does_not_sync_an_enclosing_directory_again(self):
        out = self.root / "existing" / "build"
        previous = build_artifacts(self.old, out, self.template)
        fsync = os.fsync

        def fail_enclosing_sync(fd):
            if os.path.samestat(os.fstat(fd), self.root.stat()):
                raise OSError("unnecessary enclosing directory sync")
            fsync(fd)

        with patch("os.fsync", side_effect=fail_enclosing_sync):
            current = build_artifacts(self.new, out, self.template)
        self.assertNotEqual(current, previous)
        self.assertEqual(self.snapshot(out), current)

    def test_first_activation_preserves_a_file_created_after_final_check(self):
        check = build_output._check_artifacts
        content = b"user data created before activation"

        def check_then_create(path, *args, **kwargs):
            result = check(path, *args, **kwargs)
            if path.name.startswith("generation-"):
                self.out.write_bytes(content)
            return result

        with patch.object(build_output, "_check_artifacts", check_then_create):
            with self.assertRaises(FileExistsError):
                build_artifacts(self.new, self.out, self.template)
        self.assertFalse(self.out.is_symlink())
        self.assertEqual(self.out.read_bytes(), content)

    def test_refuses_incomplete_active_generation_before_rendering(self):
        for remove_manifest_entry in (False, True):
            with self.subTest(remove_manifest_entry=remove_manifest_entry):
                out = self.root / f"build-{remove_manifest_entry}"
                report = build_artifacts(self.old, out, self.template)
                active = out.resolve(strict=True)
                (active / "program.smbp").unlink()
                manifest = active / "report.json"
                if remove_manifest_entry:
                    del report["artifacts"]["program.smbp"]
                    manifest.write_text(json.dumps(report))
                before = {path.name: path.read_bytes() for path in active.iterdir()}

                with patch("m200.cli.render_il", side_effect=AssertionError("render started")):
                    with self.assertRaisesRegex(CompileError, "active build is incomplete.*program.smbp"):
                        build_artifacts(self.new, out, self.template)
                self.assertEqual(out.resolve(strict=True), active)
                self.assertEqual({path.name: path.read_bytes() for path in out.iterdir()}, before)

    def test_rejects_non_boolean_project_generated_flag(self):
        report = build_artifacts(self.old, self.out, self.template)
        active = self.out.resolve(strict=True)
        report["project_generated"] = "true"
        (active / "report.json").write_text(json.dumps(report))

        with self.assertRaisesRegex(CompileError, "invalid active.*project_generated"):
            build_artifacts(self.new, self.out, self.template)
        self.assertEqual(self.out.resolve(strict=True), active)

    def test_rejects_short_text_writes_before_activation(self):
        previous = build_artifacts(self.old, self.out, self.template)
        active = self.out.resolve(strict=True)
        write = Path.write_text
        faults = (
            ("program.il", True, CompileError, "staged.*hash mismatch.*program.il"),
            ("source-map.json", True, CompileError, "staged.*hash mismatch.*source-map.json"),
            ("report.json", True, CompileError, "staged.*hash mismatch.*report.json"),
            ("program.audit.cpp", False, OSError, "short write.*program.audit.cpp"),
        )
        for name, false_success, error, message in faults:
            with self.subTest(name=name):
                def short_write(path, data, *args, **kwargs):
                    if path.name != name:
                        return write(path, data, *args, **kwargs)
                    if name == "source-map.json":
                        self.assertTrue(path.with_name("program.smbp").is_file())
                    written = write(path, data[:-1], *args, **kwargs)
                    return len(data) if false_success else written

                with patch.object(Path, "write_text", short_write):
                    with self.assertRaisesRegex(error, message):
                        build_artifacts(self.new, self.out, self.template)
                self.assertEqual(self.out.resolve(strict=True), active)
                self.assertEqual(self.snapshot(self.out), previous)

    def test_rejects_smbp_bytes_different_from_serialized_project(self):
        script = r'''
import os
from pathlib import Path
import sys
from m200.cli import main

phase, previous_project = sys.argv[1:3]
replace, write_bytes = os.replace, Path.write_bytes

def write_candidate(path, data):
    if phase == "serialize" and path.name == "candidate.smbp":
        # Valid XML with identical executable rungs can still have wrong bytes.
        write_bytes(path, data + b"\n<!-- unexpected bytes -->")
        return len(data)
    return write_bytes(path, data)

def replace_with_stale_project(source, target, *args, **kwargs):
    result = replace(source, target, *args, **kwargs)
    if phase == "install" and Path(source).name == "candidate.smbp" and Path(target).name == "program.smbp":
        write_bytes(Path(target), Path(previous_project).read_bytes())
    return result

Path.write_bytes = write_candidate
os.replace = replace_with_stale_project
raise SystemExit(main(sys.argv[3:]))
'''
        for phase, message in (
            ("serialize", "SMBP serialization hash mismatch for program.smbp"),
            ("install", "staged build artifact hash mismatch for program.smbp"),
        ):
            with self.subTest(phase=phase):
                out = self.root / phase
                previous = build_artifacts(self.old, out, self.template)
                pinned = out.resolve(strict=True)
                args = ["compile", str(self.sources[1]), "--template", str(TEMPLATE), "-o", str(out)]
                result = subprocess.run(
                    [sys.executable, "-c", script, phase, str(pinned / "program.smbp"), *args],
                    capture_output=True, text=True, timeout=30,
                )

                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertEqual(out.resolve(strict=True), pinned)
                self.assertEqual(self.snapshot(pinned), previous)
                self.assertEqual(list(pinned.parent.glob("generation-*")), [pinned])

                retry = subprocess.run([sys.executable, "-m", "m200", *args],
                                       capture_output=True, text=True, timeout=30)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                current = self.snapshot(out)
                self.assertEqual(current, json.loads(retry.stdout))
                self.assertNotEqual(current["artifacts"]["program.smbp"], previous["artifacts"]["program.smbp"])
                self.assertEqual(self.snapshot(pinned), previous)

    def test_rejects_report_changed_before_initial_stage_verification(self):
        previous = build_artifacts(self.old, self.out, self.template)
        pinned = self.out.resolve(strict=True)
        args = ["compile", str(self.sources[1]), "--template", str(TEMPLATE), "-o", str(self.out)]
        script = r'''
import json
from pathlib import Path
import sys
from m200 import build_output
from m200.cli import main

check = build_output._check_artifacts
def replace_report_before_verification(directory, *args, **kwargs):
    if kwargs.get("staged") and directory.name == "artifacts":
        manifest = directory / "report.json"
        report = json.loads(manifest.read_text())
        report["resources"]["memory_words"] = -1
        manifest.write_text(json.dumps(report))
    return check(directory, *args, **kwargs)

build_output._check_artifacts = replace_report_before_verification
raise SystemExit(main(sys.argv[1:]))
'''
        result = subprocess.run([sys.executable, "-c", script, *args],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(result.stdout)
        self.assertIn("staged build artifact hash mismatch for report.json", result.stderr)
        self.assertEqual(self.out.resolve(strict=True), pinned)
        self.assertEqual(self.snapshot(pinned), previous)
        self.assertEqual(list(pinned.parent.glob("generation-*")), [pinned])

        retry = subprocess.run([sys.executable, "-m", "m200", *args],
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        current = self.snapshot(self.out)
        self.assertEqual(current, json.loads(retry.stdout))
        self.assertGreaterEqual(current["resources"]["memory_words"], 0)
        self.assertEqual(self.snapshot(pinned), previous)

    def test_rechecks_both_generations_after_promotion_before_activation(self):
        for corrupt_active in (False, True):
            with self.subTest(corrupt_active=corrupt_active):
                out = self.root / f"build-{corrupt_active}"
                previous = build_artifacts(self.old, out, self.template)
                active = out.resolve(strict=True)
                replace = os.replace

                def replace_then_corrupt(source, destination, *args, **kwargs):
                    replace(source, destination, *args, **kwargs)
                    if destination.name.startswith("generation-"):
                        folder = active if corrupt_active else destination
                        (folder / "program.il").write_text("changed after promotion")

                message = "active" if corrupt_active else "staged"
                with patch("m200.build_output.os.replace", side_effect=replace_then_corrupt):
                    with self.assertRaisesRegex(CompileError, message + ".*hash mismatch.*program.il"):
                        build_artifacts(self.new, out, self.template)
                self.assertEqual(out.resolve(strict=True), active)
                self.assertEqual(list(active.parent.glob("generation-*")), [active])
                if not corrupt_active:
                    self.assertEqual(self.snapshot(out), previous)

    def test_concurrent_compiles_publish_whole_generations(self):
        previous = build_artifacts(self.old, self.out, self.template)
        pinned = self.out.resolve(strict=True)
        commands = [
            [sys.executable, "-m", "m200", "compile", str(source),
             "--template", str(TEMPLATE), "-o", str(self.out)]
            for source in self.sources
        ]
        with subprocess.Popen(commands[0], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as first:
            with subprocess.Popen(commands[1], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True) as second:
                self.assertEqual(self.snapshot(pinned), previous)
                first_out, first_err = first.communicate(timeout=60)
                self.assertEqual(self.snapshot(pinned), previous)
                second_out, second_err = second.communicate(timeout=60)
                self.assertEqual(self.snapshot(pinned), previous)
        self.assertEqual(first.returncode, 0, first_err)
        self.assertEqual(second.returncode, 0, second_err)
        reports = (json.loads(first_out), json.loads(second_out))
        self.assertIn(self.snapshot(self.out), reports)
        store = self.out.resolve(strict=True).parent
        self.assertNotEqual(self.out.resolve(strict=True), pinned)
        published = [self.snapshot(path) for path in store.glob("generation-*")]
        self.assertCountEqual(published, (previous, *reports))

    def test_decompile_uses_one_project_snapshot_across_two_rebuilds(self):
        first = build_artifacts(self.old, self.out, self.template)
        source = self.out / "program.smbp"
        original_program = read_program(source)
        self.assertFalse(original_program.tm3dq16t)
        expanded = TEMPLATE.with_name("official_tm200ce40t_tm3dq16t.smbp")
        output = self.root / "decompiled" / "program.cpp"
        script = r'''
import sys
from m200 import cli

read_program = cli.read_program

def checkpoint(label):
    print(label, file=sys.stderr, flush=True)
    if sys.stdin.readline() != "continue\n":
        raise RuntimeError("missing test acknowledgement")

def read_at_checkpoints(path):
    checkpoint("before parse")
    program = read_program(path)
    checkpoint("after parse")
    return program

cli.read_program = read_at_checkpoints
raise SystemExit(cli.main(sys.argv[1:]))
'''

        def compile_cli(source, template):
            result = subprocess.run(
                [sys.executable, "-m", "m200", "compile", str(source),
                 "--template", str(template), "-o", str(self.out)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        def resume_at(process, label, rewrite):
            self.assertTrue(select([process.stderr], [], [], 30)[0], f"missing checkpoint {label}")
            self.assertEqual(process.stderr.readline().strip(), label)
            rewrite()
            process.stdin.write("continue\n")
            process.stdin.flush()

        def publish_expanded():
            second = compile_cli(self.sources[1], expanded)
            self.assertNotEqual(second["artifacts"]["program.smbp"], first["artifacts"]["program.smbp"])
            new_program = read_program(source)
            self.assertTrue(new_program.tm3dq16t)
            self.assertNotEqual(to_cpp(new_program), to_cpp(original_program))

        def publish_original_again():
            third = compile_cli(self.sources[0], TEMPLATE)
            self.assertEqual(third["artifacts"]["program.smbp"], first["artifacts"]["program.smbp"])

        with subprocess.Popen(
            [sys.executable, "-c", script, "decompile", str(source), "-o", str(output)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as worker:
            try:
                resume_at(worker, "before parse", publish_expanded)
                resume_at(worker, "after parse", publish_original_again)
                _, error = worker.communicate(timeout=30)
                self.assertEqual(worker.returncode, 0, error)
            finally:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate(timeout=30)

        sidecar = output.with_suffix(".cpp.configuration.smbp")
        self.assertEqual(hashlib.sha256(sidecar.read_bytes()).hexdigest(), first["artifacts"]["program.smbp"])
        self.assertFalse(read_program(sidecar).tm3dq16t)
        self.assertEqual(output.read_text(), to_cpp(original_program))

    def test_concurrent_first_builds_with_case_and_unicode_aliases_share_a_store(self):
        original = self.root / "móveis"
        alias = self.root / "MO\u0301VEIS"
        original.mkdir()
        if not alias.is_dir():
            self.skipTest("test requires case-insensitive and normalization-insensitive paths")
        original.rmdir()
        commands = [
            [sys.executable, "-m", "m200", "compile", str(source),
             "--template", str(TEMPLATE), "-o", str(out)]
            for source, out in zip(self.sources, (original, alias))
        ]
        with subprocess.Popen(commands[0], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as first:
            second = subprocess.run(commands[1], capture_output=True, text=True, timeout=60)
            first_out, first_err = first.communicate(timeout=60)
        self.assertEqual(first.returncode, 0, first_err)
        self.assertEqual(second.returncode, 0, second.stderr)
        reports = (json.loads(first_out), json.loads(second.stdout))
        active = original.resolve(strict=True)
        self.assertEqual(alias.resolve(strict=True), active)
        self.assertIn(self.snapshot(active), reports)
        published = [self.snapshot(path) for path in active.parent.glob("generation-*")]
        self.assertCountEqual(published, reports)

    def test_first_build_interruption_then_retry_via_alias_recovers_the_same_store(self):
        original = self.root / "móveis"
        alias = self.root / "MO\u0301VEIS"
        original.mkdir()
        if not alias.is_dir():
            self.skipTest("test requires case-insensitive and normalization-insensitive paths")
        original.rmdir()
        script = """
import os
from pathlib import Path
import sys
from m200.cli import main
replace = os.replace

def interrupt_after_promoting(source, destination, *args, **kwargs):
    result = replace(source, destination, *args, **kwargs)
    if Path(destination).name.startswith('generation-'):
        os._exit(77)
    return result

os.replace = interrupt_after_promoting
raise SystemExit(main(sys.argv[1:]))
"""
        worker = subprocess.run(
            [sys.executable, "-c", script, "compile", str(self.sources[0]), "--template", str(TEMPLATE),
             "-o", str(original)], capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(worker.returncode, 77, worker.stderr)
        self.assertFalse(original.is_symlink())
        self.assertFalse(alias.is_symlink())
        abandoned, = (self.root / ".m200-builds").glob("*/generation-*")
        current = build_artifacts(self.new, alias, self.template)
        active = original.resolve(strict=True)
        self.assertEqual(alias.resolve(strict=True), active)
        self.assertEqual(active.parent, abandoned.parent)
        self.assertEqual(self.snapshot(active), current)
        self.assertFalse(abandoned.exists())
        self.assertEqual(list(active.parent.glob("switch-*")), [])
        self.assertEqual(list(active.parent.glob("staging-*")), [])

    def test_competing_first_writer_recovers_after_bootstrap_is_interrupted(self):
        script = r'''
import fcntl
import os
from pathlib import Path
import sys
from m200.cli import main

phase = sys.argv[1]
out, anchor = map(Path, sys.argv[2:4])

def pause():
    print("paused", flush=True)
    sys.stdin.readline()

if phase == "second":
    flock = fcntl.flock
    def report_competition(fd, operation):
        if not os.path.samestat(os.fstat(fd), anchor.stat()):
            return flock(fd, operation)
        try:
            flock(fd, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            print("blocked", flush=True)
            return flock(fd, operation)
        print("acquired", flush=True)
    fcntl.flock = report_competition
else:
    mkdir, path_mkdir = os.mkdir, Path.mkdir
    replace, symlink = os.replace, os.symlink
    def pause_after_mkdir(path, *args, **kwargs):
        result = mkdir(path, *args, **kwargs)
        if kwargs.get("dir_fd") is not None and (phase, path) in (
            ("parent", "nested"), ("storage", ".m200-builds")
        ):
            pause()
        return result

    def pause_after_storage_entry(path, *args, **kwargs):
        result = path_mkdir(path, *args, **kwargs)
        if phase == "reserve" and path.parent.name == "output-names":
            pause()
        return result

    def pause_after_promotion(source, destination, *args, **kwargs):
        result = replace(source, destination, *args, **kwargs)
        if phase == "promote" and Path(destination).name.startswith("generation-"):
            pause()
        return result

    def pause_after_symlink(source, destination, *args, **kwargs):
        result = symlink(source, destination, *args, **kwargs)
        if phase == "publish" and destination == out.name and kwargs.get("dir_fd") is not None:
            pause()
        return result

    os.mkdir = pause_after_mkdir
    Path.mkdir = pause_after_storage_entry
    os.replace = pause_after_promotion
    os.symlink = pause_after_symlink
raise SystemExit(main(sys.argv[4:]))
'''

        def launch(stack, phase, out, anchor, source):
            worker = stack.enter_context(subprocess.Popen(
                [sys.executable, "-c", script, phase, str(out), str(anchor),
                 "compile", str(source), "--template", str(TEMPLATE), "-o", str(out)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
            def stop_worker():
                if worker.poll() is None:
                    worker.kill()
            stack.callback(stop_worker)
            return worker

        def event(worker, expected):
            self.assertTrue(select([worker.stdout], [], [], 30)[0], "worker did not reach its checkpoint")
            self.assertEqual(worker.stdout.readline().strip(), expected)

        for phase in ("parent", "storage", "reserve", "promote", "publish"):
            with self.subTest(phase=phase), ExitStack() as stack:
                location = self.root / phase
                location.mkdir()
                alias = self.root / f"{phase}-alias"
                alias.symlink_to(location.name, target_is_directory=True)
                out = location / "nested" / "builds" / "fresh"
                other = alias / out.relative_to(location)
                anchor = location / "nested" if phase == "parent" else out.parent

                first = launch(stack, phase, out, anchor, self.sources[0])
                event(first, "paused")
                pinned = None
                if phase == "publish":
                    pinned = out.resolve(strict=True)
                    previous = self.snapshot(pinned)
                    fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
                    stack.callback(os.close, fd)
                else:
                    self.assertFalse(out.is_symlink())
                abandoned = None
                if phase == "promote":
                    abandoned, = (out.parent / ".m200-builds").glob("*/generation-*")
                    self.snapshot(abandoned)

                second = launch(stack, "second", other, anchor, self.sources[1])
                event(second, "acquired" if phase == "parent" else "blocked")
                if phase == "parent":
                    completed, error = second.communicate(timeout=30)
                    self.assertIsNone(first.poll())
                first.kill()
                first.communicate(timeout=30)
                self.assertEqual(first.returncode, -signal.SIGKILL)
                if phase != "parent":
                    completed, error = second.communicate(timeout=30)
                self.assertEqual(second.returncode, 0, error or completed)
                self.assertEqual(self.snapshot(out), json.loads(completed))
                active = out.resolve(strict=True)
                self.assertEqual(other.resolve(strict=True), active)
                store = active.parent
                self.assertEqual(len(list(store.glob("generation-*"))), 2 if pinned else 1)
                self.assertEqual(list(store.glob("staging-*")), [])
                self.assertEqual(list(store.glob("switch-*")), [])
                if abandoned:
                    self.assertEqual(abandoned.parent, store)
                    self.assertFalse(abandoned.exists())
                if pinned:
                    self.assertNotEqual(pinned, active)
                    self.assertEqual(self.snapshot(pinned), previous)
                    self.assert_snapshot_fd(fd, previous)

    def test_rebuild_migrates_a_real_legacy_directory(self):
        if sys.platform != "darwin" and not sys.platform.startswith("linux"):
            self.skipTest("test requires a platform with an atomic rename exchange")
        previous = build_artifacts(self.old, self.out, self.template)
        legacy = self.root / "legacy"
        shutil.copytree(self.out, legacy)
        with patch("m200.build_output._exchange_legacy", side_effect=OSError("exchange unavailable")):
            with self.assertRaisesRegex(OSError, "exchange unavailable"):
                build_artifacts(self.new, legacy, self.template)
        self.assertFalse(legacy.is_symlink())
        self.assertEqual(self.snapshot(legacy), previous)
        fd = os.open(legacy, os.O_RDONLY)
        try:
            current = build_artifacts(self.new, legacy, self.template)
            with os.fdopen(os.open("report.json", os.O_RDONLY, dir_fd=fd), encoding="utf-8") as manifest:
                self.assertEqual(json.load(manifest), previous)
        finally:
            os.close(fd)
        self.assertTrue(legacy.is_symlink())
        self.assertEqual(self.snapshot(legacy), current)
        preserved, = legacy.resolve().parent.glob("switch-*")
        self.assertEqual(self.snapshot(preserved), previous)

    def test_killed_legacy_migration_keeps_pinned_reader_after_parent_sync(self):
        if sys.platform != "darwin" and not sys.platform.startswith("linux"):
            self.skipTest("test requires a platform with an atomic rename exchange")
        previous = build_artifacts(self.old, self.out, self.template)
        legacy = self.root / "legacy"
        shutil.copytree(self.out, legacy)
        script = '''
import os
from pathlib import Path
import signal
import sys
from m200 import build_output
from m200.cli import main

out = Path(sys.argv[-1])
sync = build_output._sync

def kill_after_parent_sync(path, **kwargs):
    sync(path, **kwargs)
    if path == out.parent and out.is_symlink():
        os.kill(os.getpid(), signal.SIGKILL)

build_output._sync = kill_after_parent_sync
raise SystemExit(main(sys.argv[1:]))
'''
        fd = os.open(legacy, os.O_RDONLY | os.O_DIRECTORY)
        try:
            self.assert_snapshot_fd(fd, previous)
            interrupted = subprocess.run(
                [sys.executable, "-c", script, "compile", str(self.sources[1]),
                 "--template", str(TEMPLATE), "-o", str(legacy)],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(interrupted.returncode, -signal.SIGKILL, interrupted.stderr)
            self.assertTrue(legacy.is_symlink())
            pinned_new = legacy.resolve(strict=True)
            current = self.snapshot(pinned_new)
            self.assertNotEqual(current["artifacts"], previous["artifacts"])
            self.assertIn("LD %I0.1", (pinned_new / "program.il").read_text())
            self.assert_snapshot_fd(fd, previous)

            retry = subprocess.run(
                [sys.executable, "-m", "m200", "compile", str(self.sources[0]),
                 "--template", str(TEMPLATE), "-o", str(legacy)],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(self.snapshot(legacy), previous)
            self.assertEqual(self.snapshot(pinned_new), current)
            self.assert_snapshot_fd(fd, previous)
            store = pinned_new.parent
            retained, = store.glob("switch-v2-*")
            self.assertFalse(retained.is_symlink())
            self.assertTrue(os.path.samestat(retained.stat(), os.fstat(fd)))
            self.assertEqual(list(store.glob("staging-*")), [])
        finally:
            os.close(fd)

    def test_legacy_moved_entry_metadata_failure_reports_completed_activation(self):
        if sys.platform != "darwin" and not sys.platform.startswith("linux"):
            self.skipTest("test requires a platform with an atomic rename exchange")
        previous = build_artifacts(self.old, self.out, self.template)
        legacy = self.root / "legacy"
        shutil.copytree(self.out, legacy)
        script = '''
import errno
import os
from pathlib import Path
import sys
from m200.cli import main

out = Path(sys.argv[-1])
stat_path = os.stat

def fail_moved_entry_verification(path, *args, **kwargs):
    if Path(path).name.startswith("switch-v2-") and kwargs.get("dir_fd") is not None and os.path.islink(out):
        raise OSError(errno.EIO, "injected retained directory verification failure")
    return stat_path(path, *args, **kwargs)

os.stat = fail_moved_entry_verification
raise SystemExit(main(sys.argv[1:]))
'''
        fd = os.open(legacy, os.O_RDONLY | os.O_DIRECTORY)
        try:
            failure = subprocess.run(
                [sys.executable, "-c", script, "compile", str(self.sources[1]),
                 "--template", str(TEMPLATE), "-o", str(legacy)],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(failure.returncode, 1, failure.stderr)
            self.assertTrue(legacy.is_symlink())
            pinned_new = legacy.resolve(strict=True)
            current = self.snapshot(pinned_new)
            self.assertNotEqual(current["artifacts"], previous["artifacts"])
            self.assert_snapshot_fd(fd, previous)
            self.assertIn("complete build activated", failure.stderr)
            self.assertIn("injected retained directory verification failure", failure.stderr)

            self.assertEqual(build_artifacts(self.old, legacy, self.template), previous)
            self.assertEqual(self.snapshot(legacy), previous)
            self.assertEqual(self.snapshot(pinned_new), current)
            self.assert_snapshot_fd(fd, previous)
        finally:
            os.close(fd)

    def test_legacy_destination_changed_after_check_keeps_the_foreign_entry(self):
        if sys.platform != "darwin" and not sys.platform.startswith("linux"):
            self.skipTest("test requires a platform with an atomic rename exchange")
        previous = build_artifacts(self.old, self.out, self.template)
        legacy = self.root / "legacy"
        saved_legacy = self.root / "saved-legacy"
        foreign = self.root / "foreign"
        foreign.mkdir()
        (foreign / "manual.txt").write_bytes(b"user data")
        shutil.copytree(self.out, legacy)
        exchange = build_output._exchange_legacy
        changed = False

        def exchange_after_change(link, target, **kwargs):
            nonlocal changed
            if not changed:
                changed = True
                target.rename(saved_legacy)
                target.symlink_to(foreign.name, target_is_directory=True)
            exchange(link, target, **kwargs)

        with patch.object(build_output, "_exchange_legacy", exchange_after_change):
            with self.assertRaisesRegex(CompileError, "output entry changed during migration"):
                build_artifacts(self.new, legacy, self.template)
        self.assertEqual(os.readlink(legacy), foreign.name)
        self.assertEqual((legacy / "manual.txt").read_bytes(), b"user data")
        self.assertEqual(self.snapshot(saved_legacy), previous)
        legacy.unlink()
        saved_legacy.rename(legacy)
        self.assertEqual(self.snapshot(legacy), previous)
        current = build_artifacts(self.new, legacy, self.template)
        self.assertEqual(self.snapshot(legacy), current)

    def test_legacy_rollback_preserves_a_generation_read_during_exchange(self):
        if sys.platform != "darwin" and not sys.platform.startswith("linux"):
            self.skipTest("test requires a platform with an atomic rename exchange")
        previous = build_artifacts(self.old, self.out, self.template)
        script = r'''
import os
from pathlib import Path
import signal
import sys
from m200 import build_output
from m200.cli import main

saved, foreign = map(Path, sys.argv[1:3])
exchange = build_output._exchange_legacy

def pause_at_exchange(link, target, **kwargs):
    if not saved.exists():
        target.rename(saved)
        target.symlink_to(foreign.name, target_is_directory=True)
        exchange(link, target, **kwargs)
        print("candidate visible", flush=True)
        if sys.stdin.readline() != "continue\n":
            raise RuntimeError("missing reader acknowledgement")
    else:
        exchange(link, target, **kwargs)
        if sys.argv[3] == "kill":
            os.kill(os.getpid(), signal.SIGKILL)

build_output._exchange_legacy = pause_at_exchange
raise SystemExit(main(sys.argv[4:]))
'''
        for mode in ("return", "kill"):
            with self.subTest(mode=mode):
                legacy = self.root / f"{mode}-legacy"
                saved = self.root / f"{mode}-saved"
                foreign = self.root / f"{mode}-foreign"
                shutil.copytree(self.out, legacy)
                foreign.mkdir()
                (foreign / "manual.txt").write_bytes(b"user data")
                args = ["compile", str(self.sources[1]), "--template", str(TEMPLATE), "-o", str(legacy)]
                command = [sys.executable, "-c", script, str(saved), str(foreign), mode, *args]
                with subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
                ) as worker:
                    try:
                        self.assertTrue(select([worker.stdout], [], [], 30)[0], "worker never activated the candidate")
                        self.assertEqual(worker.stdout.readline(), "candidate visible\n")
                        pinned = legacy.resolve(strict=True)
                        report = self.snapshot(pinned)
                        self.assertNotEqual(report["artifacts"], previous["artifacts"])
                        fd = os.open(legacy, os.O_RDONLY | os.O_DIRECTORY)
                        try:
                            _, error = worker.communicate(input="continue\n", timeout=30)
                            self.assertEqual(worker.returncode, -signal.SIGKILL if mode == "kill" else 1, error)
                            if mode == "return":
                                self.assertIn("Previous destination restored", error)
                            self.assertEqual(os.readlink(legacy), foreign.name)
                            self.assertEqual((legacy / "manual.txt").read_bytes(), b"user data")
                            self.assertEqual(self.snapshot(saved), previous)
                            self.assert_snapshot_fd(fd, report)

                            # The user restores the compiler-owned destination and tries again.
                            legacy.unlink()
                            saved.rename(legacy)
                            self.assertEqual(build_artifacts(self.old, legacy, self.template), previous)
                            self.assertEqual(self.snapshot(legacy), previous)
                            self.assert_snapshot_fd(fd, report)
                            self.assertEqual(self.snapshot(pinned), report)
                            self.assertFalse(any(entry.is_symlink() for entry in pinned.parent.glob("switch-*")))
                        finally:
                            os.close(fd)
                    finally:
                        if worker.poll() is None:
                            worker.kill()
                            worker.communicate(timeout=30)

    def test_failed_legacy_restore_keeps_complete_active_build_and_foreign_link(self):
        if sys.platform != "darwin" and not sys.platform.startswith("linux"):
            self.skipTest("test requires a platform with an atomic rename exchange")
        previous = build_artifacts(self.old, self.out, self.template)
        legacy, saved = self.root / "legacy", self.root / "saved-legacy"
        foreign = self.root / "foreign"
        foreign.mkdir()
        shutil.copytree(self.out, legacy)
        exchange = build_output._exchange_legacy

        def swap_once(link, target, **kwargs):
            if saved.exists():
                raise OSError("injected restore failure")
            target.rename(saved)
            target.symlink_to(foreign, target_is_directory=True)
            exchange(link, target, **kwargs)

        with patch.object(build_output, "_exchange_legacy", swap_once):
            with self.assertRaisesRegex(OSError, "complete build activated.*injected restore failure"):
                build_artifacts(self.new, legacy, self.template)
        current = self.snapshot(legacy)
        self.assertNotEqual(current, previous)
        self.assertEqual(self.snapshot(saved), previous)
        moved, = legacy.resolve(strict=True).parent.glob("switch-*")
        self.assertEqual(os.readlink(moved), str(foreign))
        expected = {**current, "retained_output_entries": [str(moved)]}
        self.assertEqual(build_artifacts(self.new, legacy, self.template), expected)
        self.assertEqual(self.snapshot(legacy), expected)
        self.assertEqual(os.readlink(moved), str(foreign))

    def test_existing_empty_output_directory_accepts_its_first_build(self):
        if sys.platform != "darwin" and not sys.platform.startswith("linux"):
            self.skipTest("test requires a platform with an atomic rename exchange")
        self.out.mkdir()
        current = build_artifacts(self.new, self.out, self.template)
        self.assertEqual(self.snapshot(self.out), current)

    def test_legacy_retry_removes_empty_probe_left_by_interrupted_nested_writer(self):
        if sys.platform != "darwin" and not sys.platform.startswith("linux"):
            self.skipTest("test requires a platform with an atomic rename exchange")
        self.out.mkdir()
        script = r'''
import fcntl
import os
from pathlib import Path
import sys
from m200.cli import main

phase, destination = sys.argv[1], Path(sys.argv[2])
if phase == "probe":
    os.umask(0o477)
    mkdir = os.mkdir

    def pause_after_probe(name, *args, **kwargs):
        result = mkdir(name, *args, **kwargs)
        if str(name).startswith(".m200-permissions-") and kwargs.get("dir_fd") is not None:
            print(name, flush=True)
            sys.stdin.readline()
        return result

    os.mkdir = pause_after_probe
else:
    flock = fcntl.flock
    anchor = destination.stat()

    def pause_before_legacy_lock(fd, action):
        if action == fcntl.LOCK_EX and os.path.samestat(os.fstat(fd), anchor):
            try:
                return flock(fd, action | fcntl.LOCK_NB)
            except BlockingIOError:
                print("waiting for legacy lock", flush=True)
        return flock(fd, action)

    fcntl.flock = pause_before_legacy_lock

raise SystemExit(main(sys.argv[3:]))
'''
        with ExitStack() as processes:
            def launch(phase, output):
                args = ["compile", str(self.sources[1]), "--template", str(TEMPLATE), "-o", str(output)]
                command = [sys.executable, "-c", script, phase, str(self.out), *args]
                worker = processes.enter_context(subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ))
                processes.callback(lambda: worker.kill() if worker.poll() is None else None)
                return worker

            worker = launch("probe", self.out / "missing" / "nested")
            self.assertTrue(select([worker.stdout], [], [], 30)[0], "writer never created the probe")
            name = worker.stdout.readline().strip()
            self.assertRegex(name, r"^\.m200-permissions-[a-f0-9]{32}$")
            probe = self.out / name
            marker, = self.out.glob(".m200-probe-intent-*")
            old_probe = self.out / (".m200-permissions-" + "0" * 32)
            old_probe.mkdir(mode=0o300)
            self.assertCountEqual(self.out.iterdir(), (probe, marker, old_probe))
            self.assertEqual(marker.name.removeprefix(".m200-probe-intent-"),
                             probe.name.removeprefix(".m200-permissions-"))
            self.assertEqual(stat.S_IMODE(probe.stat().st_mode) & stat.S_IRWXU, 0o300)

            retry = launch("retry", self.out)
            self.assertTrue(select([retry.stdout], [], [], 30)[0], "retry never reached the legacy lock")
            self.assertEqual(retry.stdout.readline().strip(), "waiting for legacy lock")
            self.assertTrue(probe.is_dir())
            worker.kill()
            worker.communicate(timeout=30)
            self.assertEqual(worker.returncode, -signal.SIGKILL)
            completed, error = retry.communicate(timeout=30)

        self.assertEqual(retry.returncode, 0, error)
        self.assertTrue(self.out.is_symlink())
        self.assertEqual(self.snapshot(self.out), json.loads(completed))
        retained, = self.out.resolve().parent.glob("switch-v2-*")
        self.assertEqual(list(retained.iterdir()), [])

    def test_legacy_probe_recovery_preserves_nonempty_and_unrelated_entries(self):
        name = ".m200-permissions-" + "a" * 32
        for kind in ("normal mode", "wrong name", "nonempty", "symlink"):
            with self.subTest(kind=kind):
                legacy = self.root / kind
                legacy.mkdir()
                entry = legacy / (name if kind != "wrong name" else ".m200-permissions-not-a-probe")
                if kind == "symlink":
                    entry.symlink_to(self.root, target_is_directory=True)
                else:
                    entry.mkdir()
                    if kind == "nonempty":
                        (entry / "keep.txt").write_text("private to the user")
                    entry.chmod(0o700 if kind == "normal mode" else 0o300)
                    self.addCleanup(entry.chmod, 0o700)
                original = entry.lstat()

                with self.assertRaisesRegex(CompileError, "not owned by this compiler"):
                    build_artifacts(self.new, legacy, self.template)

                afterward = entry.lstat()
                self.assertTrue(os.path.samestat(original, afterward))
                self.assertEqual(original.st_mode, afterward.st_mode)
                if kind == "symlink":
                    self.assertEqual(entry.readlink(), self.root)
                if kind == "nonempty":
                    self.assertEqual((entry / "keep.txt").read_text(), "private to the user")

    def test_nested_writer_cannot_contaminate_a_concurrently_migrated_parent(self):
        if sys.platform != "darwin" and not sys.platform.startswith("linux"):
            self.skipTest("test requires a platform with an atomic rename exchange")
        self.out.mkdir()
        published = None
        mkdir = os.mkdir
        open_directory = os.open

        def migrate_parent():
            nonlocal published
            if published is None:
                worker = subprocess.run(
                    [sys.executable, "-m", "m200", "compile", str(self.sources[0]),
                     "--template", str(TEMPLATE), "-o", str(self.out)],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(worker.returncode, 0, worker.stderr)
                published = json.loads(worker.stdout)

        def migrate_before_nested_storage(path, *args, **kwargs):
            if Path(path) == self.out / ".m200-builds":
                migrate_parent()
            return mkdir(path, *args, **kwargs)

        def migrate_before_parent_lock(path, flags, *args, **kwargs):
            if flags & os.O_DIRECTORY and Path(path) == self.out:
                migrate_parent()
            return open_directory(path, flags, *args, **kwargs)

        with patch("os.mkdir", side_effect=migrate_before_nested_storage), patch(
            "os.open", side_effect=migrate_before_parent_lock
        ):
            with self.assertRaisesRegex(CompileError, "output parent changed"):
                build_artifacts(self.new, self.out / "nested", self.template)
        self.assertIsNotNone(published)
        self.assertEqual(self.snapshot(self.out), published)
        self.assertFalse((self.out / ".m200-builds").exists())

    def test_renamed_output_parent_never_writes_into_a_replacement_build(self):
        previous = build_artifacts(self.old, self.out, self.template)
        script = r'''
import os
from pathlib import Path
import sys
from m200 import build_output
from m200.cli import main

phase = sys.argv.pop(1)
out = Path(sys.argv[-1])
prepare = build_output._prepare_private_directory
lock_directory = build_output._lock_directory
symlink, path_symlink = os.symlink, Path.symlink_to
paused = False

def checkpoint():
    global paused
    if not paused:
        paused = True
        print("ready to rename parent", file=sys.stderr, flush=True)
        if sys.stdin.readline() != "continue\n":
            raise RuntimeError("missing test acknowledgement")

def before_storage(path, *args, **kwargs):
    if phase == "bootstrap" and path == out.parent / ".m200-builds":
        checkpoint()
    return prepare(path, *args, **kwargs)

def before_ancestor_lock(path, *args, **kwargs):
    if phase == "appeared" and path == out.parent.parent:
        checkpoint()
    return lock_directory(path, *args, **kwargs)

def before_path_link(path, *args, **kwargs):
    if phase == "activate" and path == out:
        checkpoint()
    return path_symlink(path, *args, **kwargs)

def before_link(source, destination, *args, **kwargs):
    if phase == "activate" and Path(destination) in (out, Path(out.name)):
        checkpoint()
    return symlink(source, destination, *args, **kwargs)

build_output._prepare_private_directory = before_storage
build_output._lock_directory = before_ancestor_lock
Path.symlink_to = before_path_link
os.symlink = before_link
raise SystemExit(main(sys.argv[1:]))
'''
        for phase in ("bootstrap", "activate", "appeared"):
            with self.subTest(phase=phase), ExitStack() as readers:
                parent = self.root / f"{phase}-parent"
                moved = self.root / f"{phase}-moved"
                incoming = self.root / f"{phase}-legacy"
                if phase != "appeared":
                    parent.mkdir()
                shutil.copytree(self.out, incoming)
                fd = os.open(incoming, os.O_RDONLY | os.O_DIRECTORY)
                readers.callback(os.close, fd)
                out = parent / "nested"
                command = [sys.executable, "-c", script, phase, "compile", str(self.sources[1]),
                           "--template", str(TEMPLATE), "-o", str(out)]
                with subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ) as worker:
                    try:
                        self.assertTrue(select([worker.stderr], [], [], 30)[0])
                        self.assertEqual(worker.stderr.readline().strip(), "ready to rename parent")
                        if phase != "appeared":
                            parent.rename(moved)
                        incoming.rename(parent)
                        stdout, error = worker.communicate(input="continue\n", timeout=30)
                        self.assertEqual(worker.returncode, 1, stdout or error)
                        diagnosis = ("inside an existing compiler build" if phase == "appeared"
                                     else "output parent changed")
                        self.assertIn(diagnosis, error)
                        self.assertFalse(stdout)
                    finally:
                        if worker.poll() is None:
                            worker.kill()
                            worker.communicate(timeout=30)
                self.assertTrue(os.path.samestat(parent.stat(), os.fstat(fd)))
                self.assert_snapshot_fd(fd, previous)
                self.assertFalse((parent / ".m200-builds").exists())
                self.assertFalse(out.is_symlink())
                if phase == "activate":
                    self.assertNotEqual(self.snapshot(moved / out.name)["artifacts"], previous["artifacts"])

                parent.rename(incoming)
                if phase == "appeared":
                    parent.mkdir()
                else:
                    moved.rename(parent)
                current = build_artifacts(self.new, out, self.template)
                self.assertEqual(self.snapshot(out), current)
                self.assert_snapshot_fd(fd, previous)

    @unittest.skipUnless(sys.platform == "darwin" or sys.platform.startswith("linux"),
                         "test requires native rename exchange")
    def test_modern_exchange_after_parent_rename_uses_the_locked_tree(self):
        script = r'''
import os
import signal
import sys
from m200 import build_output
from m200.cli import main

mode = sys.argv.pop(1)
exchange = build_output._rename_publication_entry
paused = False

def pause_before_exchange(source, destination, *args, **kwargs):
    global paused
    if not paused:
        paused = True
        print("before modern exchange", file=sys.stderr, flush=True)
        if sys.stdin.readline() != "continue\n":
            raise RuntimeError("missing test acknowledgement")
    result = exchange(source, destination, *args, **kwargs)
    if mode == "kill":
        os.kill(os.getpid(), signal.SIGKILL)
    return result

build_output._rename_publication_entry = pause_before_exchange
raise SystemExit(main(sys.argv[1:]))
'''
        for mode in ("kill", "return"):
            with self.subTest(mode=mode), ExitStack() as readers:
                parent = self.root / f"{mode}-live"
                copy = self.root / f"{mode}-replica"
                moved = self.root / f"{mode}-moved"
                out = parent / "build"
                previous = build_artifacts(self.old, out, self.template)
                old_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
                readers.callback(os.close, old_fd)
                relative_store = out.resolve(strict=True).parent.relative_to(parent)
                command = [sys.executable, "-c", script, mode, "compile", str(self.sources[1]),
                           "--template", str(TEMPLATE), "-o", str(out)]
                with subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ) as worker:
                    try:
                        self.assertTrue(select([worker.stderr], [], [], 30)[0])
                        self.assertEqual(worker.stderr.readline().strip(), "before modern exchange")
                        shutil.copytree(parent, copy, symlinks=True)
                        foreign = copy / out.name
                        foreign.unlink()
                        foreign.write_bytes(b"user file in replacement tree")
                        identity = foreign.stat()
                        store = copy / relative_store
                        entries = {path.name: path.lstat() for path in store.iterdir()}
                        parent.rename(moved)
                        copy.rename(parent)
                        completed, error = worker.communicate(input="continue\n", timeout=30)
                        self.assertEqual(worker.returncode, -signal.SIGKILL if mode == "kill" else 1, error)
                        self.assertFalse(completed)
                        if mode == "return":
                            self.assertIn("output parent changed", error)
                    finally:
                        if worker.poll() is None:
                            worker.kill()
                            worker.communicate(timeout=30)
                self.assertTrue(os.path.samestat(out.lstat(), identity))
                self.assertEqual(out.read_bytes(), b"user file in replacement tree")
                current_entries = {path.name: path.lstat() for path in (parent / relative_store).iterdir()}
                self.assertEqual(entries.keys(), current_entries.keys())
                for name, entry in entries.items():
                    self.assertTrue(os.path.samestat(entry, current_entries[name]))

                relocated = moved / out.name
                committed = self.snapshot(relocated)
                self.assertNotEqual(committed["artifacts"], previous["artifacts"])
                visible_fd = os.open(relocated, os.O_RDONLY | os.O_DIRECTORY)
                readers.callback(os.close, visible_fd)
                self.assertEqual(build_artifacts(self.old, relocated, self.template), previous)
                self.assertEqual(self.snapshot(relocated), previous)
                self.assert_snapshot_fd(old_fd, previous)
                self.assert_snapshot_fd(visible_fd, committed)
                self.assertEqual(list((moved / relative_store).glob("switch-*")), [])
                self.assertTrue(os.path.samestat(out.lstat(), identity))

    @unittest.skipUnless(sys.platform == "darwin" or sys.platform.startswith("linux"),
                         "test requires native rename exchange")
    def test_final_sync_detects_a_rebound_publication_before_acknowledgement(self):
        script = r'''
import os
from pathlib import Path
import sys
from m200 import build_output
from m200.cli import main

out = Path(sys.argv[-1])
previous = out.resolve(strict=True)
parent = out.parent.stat()
store = previous.parent.stat()
sync_directory = build_output._sync

def pause_during_final_sync(path, *args, **kwargs):
    if path == out.parent and out.resolve() != previous:
        print("before final sync", file=sys.stderr, flush=True)
        if sys.stdin.readline() != "continue\n":
            raise RuntimeError("missing test acknowledgement")
        if kwargs.get("fd") is None:
            raise RuntimeError("final parent sync did not use the locked descriptor")
    descriptor = kwargs.get("fd")
    if descriptor is not None:
        expected = parent if path == out.parent else store
        if not os.path.samestat(os.fstat(descriptor), expected):
            raise RuntimeError("final sync used a different directory inode")
    return sync_directory(path, *args, **kwargs)

build_output._sync = pause_during_final_sync
raise SystemExit(main(sys.argv[1:]))
'''
        for altered in ("parent", "entry", "generation"):
            with self.subTest(altered=altered), ExitStack() as readers:
                parent = self.root / f"{altered}-original"
                out = parent / "build"
                previous = build_artifacts(self.old, out, self.template)
                old_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
                readers.callback(os.close, old_fd)
                command = [sys.executable, "-c", script, "compile", str(self.sources[1]),
                           "--template", str(TEMPLATE), "-o", str(out)]
                with subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ) as worker:
                    try:
                        self.assertTrue(select([worker.stderr], [], [], 30)[0])
                        self.assertEqual(worker.stderr.readline().strip(), "before final sync")
                        committed = self.snapshot(out)
                        self.assertNotEqual(committed["artifacts"], previous["artifacts"])
                        visible_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
                        readers.callback(os.close, visible_fd)
                        if altered == "parent":
                            replacement = self.root / "copy"
                            moved = self.root / "relocated"
                            shutil.copytree(parent, replacement, symlinks=True)
                            foreign = replacement / out.name
                            foreign.unlink()
                            foreign.write_bytes(b"user entry during final sync")
                            foreign_info = foreign.stat()
                            parent.rename(moved)
                            replacement.rename(parent)
                            retry_output = moved / out.name
                        elif altered == "entry":
                            saved = out.with_name("saved-link")
                            out.rename(saved)
                            out.write_bytes(b"user entry during final sync")
                            foreign_info = out.stat()
                            retry_output = out
                        else:
                            original_generation = out.resolve(strict=True)
                            moved_generation = original_generation.with_name("saved-generation")
                            original_generation.rename(moved_generation)
                            retry_output = out
                        stdout, error = worker.communicate(input="continue\n", timeout=30)
                        self.assertEqual(worker.returncode, 1, error)
                        self.assertIn(f"output {altered} changed", error)
                        self.assertNotIn("complete build activated at", error)
                        self.assertEqual(stdout, "")
                    finally:
                        if worker.poll() is None:
                            worker.kill()
                            worker.communicate(timeout=30)
                if altered == "generation":
                    self.assertTrue(out.is_symlink())
                    self.assertFalse(out.exists())
                    self.assertTrue(os.path.samestat(moved_generation.stat(), os.fstat(visible_fd)))
                    moved_generation.rename(original_generation)
                else:
                    self.assertTrue(os.path.samestat(out.lstat(), foreign_info))
                    self.assertEqual(out.read_bytes(), b"user entry during final sync")
                if altered == "entry":
                    out.rename(out.with_name("user-file"))
                    saved.rename(out)
                self.assertEqual(self.snapshot(retry_output), committed)
                self.assertEqual(build_artifacts(self.old, retry_output, self.template), previous)
                self.assertEqual(self.snapshot(retry_output), previous)
                self.assert_snapshot_fd(old_fd, previous)
                self.assert_snapshot_fd(visible_fd, committed)

    def test_final_sync_refuses_acknowledgement_for_changed_artifacts(self):
        script = r'''
import os
from pathlib import Path
import sys
from m200 import build_output
from m200.cli import main

phase = sys.argv.pop(1)
out = Path(sys.argv[-1])
sync = build_output._sync
open_file = os.open

def pause():
    print("ready for external edit", file=sys.stderr, flush=True)
    if sys.stdin.readline() != "continue\n":
        raise RuntimeError("missing test acknowledgement")

def pause_before_final_sync(path, **kwargs):
    if phase != "scan" and path == out.parent and kwargs.get("fd") is not None:
        pause()
    return sync(path, **kwargs)

def pause_during_scan(path, *args, **kwargs):
    if phase == "scan" and path == "source-map.json" and kwargs.get("dir_fd") is not None:
        pause()
    return open_file(path, *args, **kwargs)

build_output._sync = pause_before_final_sync
os.open = pause_during_scan
raise SystemExit(main(sys.argv[1:]))
'''
        for change in ("edit", "replace", "remove", "manifest", "scan"):
            with self.subTest(change=change), ExitStack() as readers:
                out = self.root / change
                previous = build_artifacts(self.old, out, self.template)
                old_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
                readers.callback(os.close, old_fd)
                command = [sys.executable, "-c", script, change, "compile", str(self.sources[1]),
                           "--template", str(TEMPLATE), "-o", str(out)]
                with subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ) as worker:
                    try:
                        self.assertTrue(select([worker.stderr], [], [], 30)[0])
                        self.assertEqual(worker.stderr.readline().strip(), "ready for external edit")
                        generation = out.resolve(strict=True)
                        committed = self.snapshot(generation)
                        self.assertNotEqual(committed["artifacts"], previous["artifacts"])
                        directory_info = generation.stat()
                        name = "report.json" if change == "manifest" else "program.il"
                        artifact = generation / name
                        original = artifact.read_bytes()
                        saved = self.root / f"{change}-saved"
                        external = b"externally edited artifact"
                        if change == "manifest":
                            external = original + b" \n"
                        if change == "replace":
                            saved.write_bytes(external)
                            saved.replace(artifact)
                        elif change == "remove":
                            artifact.rename(saved)
                        else:
                            artifact.write_bytes(external)
                        info = artifact.lstat() if change != "remove" else None
                        stdout, error = worker.communicate(input="continue\n", timeout=30)
                        self.assertEqual(worker.returncode, 1, error)
                        self.assertEqual(stdout, "")
                        self.assertIn("could not confirm build", error)
                        if change == "scan":
                            diagnostic = "artifact changed while being verified: program.il"
                        elif change == "remove":
                            diagnostic = "missing program.il"
                        else:
                            diagnostic = f"hash mismatch for {name}"
                        self.assertIn(diagnostic, error)
                    finally:
                        if worker.poll() is None:
                            worker.kill()
                            worker.communicate(timeout=30)

                self.assertEqual(out.resolve(strict=True), generation)
                self.assertTrue(os.path.samestat(generation.stat(), directory_info))
                self.assert_snapshot_fd(old_fd, previous)
                if change == "remove":
                    self.assertFalse(artifact.exists())
                    self.assertEqual(saved.read_bytes(), original)
                    saved.rename(artifact)
                else:
                    self.assertTrue(os.path.samestat(artifact.lstat(), info))
                    self.assertEqual(artifact.read_bytes(), external)
                    artifact.rename(saved)
                    artifact.write_bytes(original)
                self.assertEqual(self.snapshot(generation), committed)
                self.assertEqual(build_artifacts(self.old, out, self.template), previous)
                self.assertEqual(self.snapshot(out), previous)
                self.assertEqual(self.snapshot(generation), committed)

    def test_rebuild_without_template_drops_smbp_from_active_generation(self):
        build_artifacts(self.old, self.out, self.template)
        pinned = self.out.resolve(strict=True)
        current = build_artifacts(self.new, self.out)
        self.assertFalse(current["project_generated"])
        self.assertEqual({path.name for path in self.out.iterdir()},
                         {"report.json", *current["artifacts"]})
        self.assertFalse((self.out / "program.smbp").exists())
        self.assertTrue((pinned / "program.smbp").is_file())

    def test_foreign_output_symlink_is_refused(self):
        foreign = self.root / "foreign"
        build_artifacts(self.old, foreign, self.template)
        previous = self.snapshot(foreign)
        self.out.symlink_to(foreign, target_is_directory=True)
        with self.assertRaisesRegex(CompileError, "output.*symlink"):
            build_artifacts(self.new, self.out, self.template)
        self.assertEqual(os.readlink(self.out), str(foreign))
        self.assertEqual(self.snapshot(foreign), previous)

    def test_same_entry_uses_one_store_on_case_insensitive_filesystems(self):
        build_artifacts(self.old, self.out, self.template)
        alias = self.out.with_name(self.out.name.upper())
        if not alias.exists():
            self.skipTest("test requires a case-insensitive filesystem")
        current = build_artifacts(self.new, alias, self.template)
        self.assertEqual(self.snapshot(self.out), current)
        self.assertEqual(self.snapshot(alias), current)

    def test_case_alias_preserves_identity_with_a_hard_linked_symlink(self):
        previous = build_artifacts(self.old, self.out, self.template)
        pinned = self.out.resolve(strict=True)
        alias = self.out.with_name(self.out.name.upper())
        if not alias.is_symlink():
            self.skipTest("test requires a case-insensitive filesystem")
        foreign = self.root / "foreign"
        try:
            os.link(self.out, foreign, follow_symlinks=False)
        except (OSError, NotImplementedError):
            self.skipTest("test requires hard links to symlinks")
        self.assertTrue(foreign.is_symlink())
        with self.assertRaisesRegex(CompileError, "output symlink is not owned"):
            build_artifacts(self.new, foreign.with_name(foreign.name.upper()), self.template)
        self.assertEqual(self.out.resolve(strict=True), pinned)
        self.assertEqual(self.snapshot(self.out), previous)
        current = build_artifacts(self.new, alias, self.template)
        self.assertEqual(self.snapshot(self.out), current)
        self.assertEqual(foreign.resolve(strict=True), pinned)

    def test_retry_repairs_inaccessible_metadata_from_interrupted_store_bootstrap(self):
        if os.geteuid() == 0:
            self.skipTest("test requires ordinary POSIX permission checks")
        script = '''
import os
from pathlib import Path
import signal
import sys
from m200.cli import main

phase, blocked = sys.argv[1], Path(sys.argv[2])
os.umask(int(sys.argv[3], 8))
mkdir, entry_mkdir, open_file = Path.mkdir, os.mkdir, os.open

def stop_after_directory_creation(path, *args, **kwargs):
    result = mkdir(path, *args, **kwargs)
    if phase != "lock" and path == blocked:
        os.kill(os.getpid(), signal.SIGKILL)
    return result

def stop_after_storage_creation(path, *args, **kwargs):
    result = entry_mkdir(path, *args, **kwargs)
    if phase == "storage" and path == blocked.name and kwargs.get("dir_fd") is not None:
        os.kill(os.getpid(), signal.SIGKILL)
    return result

def stop_after_lock_creation(path, flags, *args, **kwargs):
    fd = open_file(path, flags, *args, **kwargs)
    if phase == "lock" and flags & os.O_CREAT and Path(path) == blocked:
        os.kill(os.getpid(), signal.SIGKILL)
    return fd

Path.mkdir = stop_after_directory_creation
os.mkdir = stop_after_storage_creation
os.open = stop_after_lock_creation
raise SystemExit(main(sys.argv[4:]))
'''
        for mask in (0o777, 0o477):
            for phase in ("storage", "lock", "names", "generation_store"):
                with self.subTest(mask=oct(mask), phase=phase):
                    location = self.root / f"{mask}-{phase}"
                    location.mkdir()
                    out, seed = location / "fresh", location / "seed"
                    storage = location / ".m200-builds"
                    previous = None
                    if phase == "storage":
                        blocked = storage
                    elif phase == "lock":
                        storage.mkdir()
                        blocked = storage / "lock"
                    else:
                        if phase == "names":
                            seed.mkdir()
                            blocked = storage / "output-names"
                        else:
                            blocked = storage / hashlib.sha256(os.fsencode(out.name)).hexdigest()
                        previous = build_artifacts(self.old, seed, self.template)
                    args = ["compile", str(self.sources[1]), "--template", str(TEMPLATE), "-o", str(out)]
                    interrupted = subprocess.run(
                        [sys.executable, "-c", script, phase, str(blocked), oct(mask), *args],
                        capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(interrupted.returncode, -signal.SIGKILL, interrupted.stderr)
                    try:
                        mode = 0o666 if phase == "lock" else 0o777
                        before = blocked.stat()
                        self.assertEqual(stat.S_IMODE(before.st_mode), mode & ~mask)
                        self.assertFalse(out.is_symlink())
                        retry = subprocess.run(
                            [sys.executable, "-m", "m200", *args],
                            capture_output=True, text=True, timeout=30,
                        )
                        self.assertEqual(retry.returncode, 0, retry.stderr)
                        self.assertEqual(self.snapshot(out), json.loads(retry.stdout))
                        after = blocked.stat()
                        self.assertTrue(os.path.samestat(before, after))
                        self.assertEqual(stat.S_IMODE(after.st_mode) & 0o077, 0)
                        if previous is not None:
                            self.assertEqual(self.snapshot(seed), previous)
                    finally:
                        blocked.chmod(0o600 if phase == "lock" else 0o700)

    def test_private_lock_recovery_preserves_inaccessible_nonempty_or_linked_files(self):
        if os.geteuid() == 0:
            self.skipTest("test requires ordinary POSIX permission checks")
        for linked in (False, True):
            with self.subTest(linked=linked):
                location = self.root / f"unexpected-lock-{linked}"
                storage = location / ".m200-builds"
                storage.mkdir(parents=True)
                lock = storage / "lock"
                backing = location / "other-file" if linked else lock
                data = b"" if linked else b"unrecognized lock contents"
                backing.write_bytes(data)
                if linked:
                    os.link(backing, lock)
                backing.chmod(0o200)
                try:
                    with self.assertRaises(PermissionError):
                        build_artifacts(self.new, location / "fresh", self.template)
                    self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o200)
                    self.assertEqual(stat.S_IMODE(backing.stat().st_mode), 0o200)
                    self.assertFalse((location / "fresh").is_symlink())
                finally:
                    backing.chmod(0o600)
                self.assertEqual(backing.read_bytes(), data)

    def test_retry_clears_inaccessible_staging_left_by_killed_writer(self):
        if os.geteuid() == 0:
            self.skipTest("test requires ordinary POSIX permission checks")
        script = '''
import os
from pathlib import Path
import signal
import sys
from m200.cli import main

phase = sys.argv[1]
os.umask(0o777 if phase == "empty" else 0o477)
mkdir, write_text = Path.mkdir, Path.write_text

def stop_after_staging(path, *args, **kwargs):
    result = mkdir(path, *args, **kwargs)
    if phase == "empty" and Path(path).name.startswith("staging-"):
        os.kill(os.getpid(), signal.SIGKILL)
    return result

def stop_after_artifact(path, *args, **kwargs):
    result = write_text(path, *args, **kwargs)
    if phase == "populated" and path.name == "program.m200.json":
        os.kill(os.getpid(), signal.SIGKILL)
    return result

Path.mkdir, Path.write_text = stop_after_staging, stop_after_artifact
raise SystemExit(main(sys.argv[2:]))
'''
        for phase, mode in (("empty", 0), ("populated", 0o300)):
            with self.subTest(phase=phase):
                out = self.root / phase
                previous = build_artifacts(self.old, out, self.template)
                pinned = out.resolve(strict=True)
                args = ["compile", str(self.sources[1]), "--template", str(TEMPLATE), "-o", str(out)]
                interrupted = subprocess.run(
                    [sys.executable, "-c", script, phase, *args],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(interrupted.returncode, -signal.SIGKILL, interrupted.stderr)
                abandoned, = pinned.parent.glob("staging-*")
                intent, = pinned.parent.glob("draft-intent-*")
                self.assertEqual(stat.S_IMODE(abandoned.stat().st_mode), mode)
                try:
                    if phase == "populated":
                        self.assertGreater((abandoned / "artifacts/program.m200.json").stat().st_size, 0)
                    self.assertEqual(self.snapshot(out), previous)
                    retry = subprocess.run(
                        [sys.executable, "-m", "m200", *args],
                        capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    self.assertEqual(self.snapshot(out), json.loads(retry.stdout))
                    self.assertEqual(self.snapshot(pinned), previous)
                    self.assertFalse(abandoned.exists())
                    self.assertFalse(intent.is_symlink())
                finally:
                    if abandoned.is_dir():
                        abandoned.chmod(0o700)
                        draft = abandoned / "artifacts"
                        if draft.is_dir():
                            draft.chmod(0o700)

    def test_retry_reclaims_native_candidate_only_with_verified_draft_layout(self):
        script = r'''
import os
from pathlib import Path
import signal
import sys
from m200.cli import main

phase = sys.argv.pop(1)
mkdir, write_bytes = os.mkdir, Path.write_bytes

def stop_after_candidate_directory(path, *args, **kwargs):
    result = mkdir(path, *args, **kwargs)
    if phase == "empty" and Path(path).name.startswith(".m200-candidate-"):
        os.kill(os.getpid(), signal.SIGKILL)
    return result

def stop_after_candidate_write(path, data):
    if path.name == "candidate.smbp":
        write_bytes(path, data[:31] if phase == "partial" else data)
        os.kill(os.getpid(), signal.SIGKILL)
    return write_bytes(path, data)

os.mkdir = stop_after_candidate_directory
Path.write_bytes = stop_after_candidate_write
raise SystemExit(main(sys.argv[1:]))
'''
        for phase in ("empty", "partial", "complete", "unrelated"):
            with self.subTest(phase=phase):
                out = self.root / f"candidate-{phase}"
                previous = build_artifacts(self.old, out, self.template)
                pinned = out.resolve(strict=True)
                command = ["compile", str(self.sources[1]), "--template", str(TEMPLATE), "-o", str(out)]
                interrupted = subprocess.run(
                    [sys.executable, "-c", script, phase, *command],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(interrupted.returncode, -signal.SIGKILL, interrupted.stderr)
                stage, = pinned.parent.glob("staging-*")
                intent, = pinned.parent.glob("draft-intent-*")
                temporary, = (stage / "artifacts").glob(".m200-candidate-*")
                candidate = temporary / "candidate.smbp"
                if phase == "empty":
                    self.assertEqual(list(temporary.iterdir()), [])
                elif phase == "partial":
                    self.assertEqual(candidate.stat().st_size, 31)
                else:
                    self.assertTrue(candidate.read_bytes().endswith(b"</ProjectDescriptor>"))
                if phase == "unrelated":
                    foreign = self.root / "foreign-candidate-content"
                    foreign.write_bytes(b"user bytes")
                    candidate.unlink()
                    candidate.symlink_to(foreign)
                self.assertEqual(self.snapshot(out), previous)
                retry = subprocess.run([sys.executable, "-m", "m200", *command],
                                       capture_output=True, text=True, timeout=30)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertEqual(self.snapshot(out), json.loads(retry.stdout))
                self.assertEqual(self.snapshot(pinned), previous)
                self.assertEqual(stage.is_dir(), phase == "unrelated")
                self.assertEqual(intent.is_symlink(), phase == "unrelated")
                if phase == "unrelated":
                    self.assertEqual(os.readlink(candidate), str(foreign))
                    self.assertEqual(foreign.read_bytes(), b"user bytes")

    def test_staging_cleanup_failure_prevents_activation_and_allows_retry(self):
        rmtree = shutil.rmtree

        def fail_empty_staging_cleanup(path, *args, **kwargs):
            stage = Path(path)
            if stage.name.startswith("staging-") and stage.is_dir() and not (stage / "artifacts").exists():
                raise OSError(errno.EIO, "injected empty staging cleanup failure")
            return rmtree(path, *args, **kwargs)

        for with_active in (False, True):
            with self.subTest(with_active=with_active):
                out = self.root / str(with_active)
                if with_active:
                    previous = build_artifacts(self.old, out, self.template)
                    pinned = out.resolve(strict=True)
                with patch("shutil.rmtree", side_effect=fail_empty_staging_cleanup):
                    with self.assertRaisesRegex(OSError, "injected empty staging cleanup failure"):
                        build_artifacts(self.new, out, self.template)
                if with_active:
                    self.assertEqual(out.resolve(strict=True), pinned)
                    self.assertEqual(self.snapshot(out), previous)
                else:
                    self.assertFalse(out.exists())
                    self.assertFalse(out.is_symlink())

                current = build_artifacts(self.new, out, self.template)
                self.assertEqual(self.snapshot(out), current)
                if with_active:
                    self.assertEqual(self.snapshot(pinned), previous)
                store = out.resolve(strict=True).parent
                self.assertEqual(list(store.glob("staging-*")), [])
                self.assertEqual(list(store.glob("switch-*")), [])

    @unittest.skipUnless(sys.platform == "darwin" and os.geteuid() != 0,
                         "test requires macOS ACLs and a non-root writer")
    def test_restrictive_mask_cannot_publish_an_unreadable_symlink(self):
        script = '''
import os
from pathlib import Path
import signal
import sys
from m200.cli import main

os.umask(0o400)
if sys.argv.pop(1) == "kill":
    symlink_to = Path.symlink_to

    def kill_after_switch(path, *args, **kwargs):
        symlink_to(path, *args, **kwargs)
        if path.name.startswith("switch-v2-"):
            os.kill(os.getpid(), signal.SIGKILL)

    Path.symlink_to = kill_after_switch
raise SystemExit(main(sys.argv[1:]))
'''
        for existing in (False, True):
            with self.subTest(existing=existing), ExitStack() as readers:
                parent = self.root / f"restricted-link-{existing}"
                parent.mkdir()
                subprocess.run(
                    ["/bin/chmod", "+a", "everyone allow read,file_inherit,directory_inherit", str(parent)],
                    capture_output=True, text=True, check=True,
                )
                out = parent / "build"
                previous = None
                if existing:
                    previous = build_artifacts(self.old, out, self.template)
                    old_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
                    readers.callback(os.close, old_fd)
                command = ["compile", str(self.sources[1]), "--template", str(TEMPLATE), "-o", str(out)]
                interrupted = subprocess.run(
                    [sys.executable, "-c", script, "kill", *command],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(interrupted.returncode, -signal.SIGKILL, interrupted.stderr)
                marker, = (parent / ".m200-builds").glob("*/switch-v2-*")
                self.assertFalse(marker.lstat().st_mode & stat.S_IRUSR)
                if existing:
                    self.assertEqual(self.snapshot(out), previous)
                else:
                    self.assertFalse(out.is_symlink())
                completed = subprocess.run(
                    [sys.executable, "-c", script, "run", *command],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertFalse(marker.is_symlink())
                activated = out.resolve(strict=True)
                current = self.snapshot(out)
                self.assertEqual(current, json.loads(completed.stdout))
                self.assertTrue(out.lstat().st_mode & stat.S_IRUSR)
                self.assertFalse((activated / "report.json").stat().st_mode & stat.S_IRUSR)
                retry = build_artifacts(self.old, out, self.template)
                self.assertEqual(self.snapshot(out), retry)
                self.assertEqual(self.snapshot(activated), current)
                if existing:
                    self.assert_snapshot_fd(old_fd, previous)

    @unittest.skipUnless(sys.platform == "darwin" and os.geteuid() != 0,
                         "test requires Darwin symlink permissions and a non-root writer")
    def test_recovers_public_symlink_left_unreadable_by_previous_writer(self):
        for mask in (0o400, 0o422, 0o477):
            with self.subTest(mask=oct(mask)), ExitStack() as readers:
                out = self.root / f"previous-mask-{mask:o}"
                previous = build_artifacts(self.old, out, self.template)
                pinned = out.resolve(strict=True)
                target = os.readlink(out)
                out.unlink()
                subprocess.run(
                    [sys.executable, "-c", "import os, sys; os.umask(int(sys.argv[1], 8)); os.symlink(*sys.argv[2:])",
                     oct(mask), target, str(out)], capture_output=True, check=True, timeout=30,
                )
                self.assertEqual(stat.S_IMODE(out.lstat().st_mode), 0o777 & ~mask)
                with self.assertRaises(PermissionError):
                    os.readlink(out)
                fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
                readers.callback(os.close, fd)
                self.assert_snapshot_fd(fd, previous)
                with patch("m200.build_output.os.chmod", side_effect=AssertionError("link mode changed")):
                    current = build_artifacts(self.new, out, self.template)
                self.assertEqual(self.snapshot(out), current)
                self.assertNotEqual(out.resolve(strict=True), pinned)
                self.assertEqual(self.snapshot(pinned), previous)
                self.assert_snapshot_fd(fd, previous)

    @unittest.skipUnless(sys.platform == "darwin" and os.geteuid() != 0,
                         "test requires Darwin symlink permissions and a non-root writer")
    def test_refuses_unreadable_symlink_to_a_different_generation_store(self):
        other = self.root / "another-build"
        previous = build_artifacts(self.old, other, self.template)
        foreign = other.resolve(strict=True)
        self.out.symlink_to(foreign.relative_to(self.root), target_is_directory=True)
        os.chmod(self.out, 0o355, follow_symlinks=False)
        before = self.out.lstat()
        with patch("m200.build_output.os.chmod", side_effect=AssertionError("link mode changed")):
            with self.assertRaises(PermissionError):
                build_artifacts(self.new, self.out, self.template)
        after = self.out.lstat()
        self.assertTrue(os.path.samestat(before, after))
        self.assertEqual(before.st_mode, after.st_mode)
        self.assertEqual(self.snapshot(foreign), previous)

    @unittest.skipUnless(sys.platform == "darwin" and os.geteuid() != 0,
                         "test requires Darwin symlink permissions and a non-root writer")
    def test_failed_rebuild_of_unreadable_symlink_keeps_the_original_error(self):
        previous = build_artifacts(self.old, self.out, self.template)
        pinned = self.out.resolve(strict=True)
        os.chmod(self.out, 0o355, follow_symlinks=False)
        before = self.out.lstat()
        check = build_output._check_artifacts

        def fail_after_promotion(directory, allowed, **options):
            if options.get("staged") and directory.name.startswith("generation-"):
                raise OSError(errno.EIO, "injected verification failure after promotion")
            return check(directory, allowed, **options)

        with patch.object(build_output, "_check_artifacts", side_effect=fail_after_promotion):
            with self.assertRaisesRegex(OSError, "injected verification failure after promotion"):
                build_artifacts(self.new, self.out, self.template)
        after = self.out.lstat()
        self.assertTrue(os.path.samestat(before, after))
        self.assertEqual(before.st_mode, after.st_mode)
        self.assertEqual(self.snapshot(self.out), previous)
        self.assertEqual(list(pinned.parent.iterdir()), [pinned])

        current = build_artifacts(self.new, self.out, self.template)
        self.assertEqual(self.snapshot(self.out), current)
        self.assertEqual(self.snapshot(pinned), previous)

    def test_sync_failure_reports_when_complete_new_build_is_already_active(self):
        previous = build_artifacts(self.old, self.out, self.template)
        pinned = self.out.resolve(strict=True)
        sync = build_output._sync
        attempts = []

        def fail_after_activation(path, **kwargs):
            if self.out.resolve(strict=True) != pinned:
                attempts.append(path)
                action = "output parent" if path == self.root else "generation store"
                raise OSError(f"injected {action} sync failure")
            sync(path, **kwargs)

        with ExitStack() as readers:
            old_fd = os.open(self.out, os.O_RDONLY | os.O_DIRECTORY)
            readers.callback(os.close, old_fd)
            with patch("m200.build_output._sync", side_effect=fail_after_activation):
                with self.assertRaisesRegex(OSError, "complete build activated.*sync failed") as failure:
                    build_artifacts(self.new, self.out, self.template)
            self.assertEqual(attempts, [self.root, pinned.parent])
            self.assertIn("injected output parent sync failure", str(failure.exception))
            self.assertIn("injected generation store sync failure", str(failure.exception))
            current = self.snapshot(self.out)
            self.assertNotEqual(current["artifacts"], previous["artifacts"])
            new_fd = os.open(self.out, os.O_RDONLY | os.O_DIRECTORY)
            readers.callback(os.close, new_fd)
            self.assertEqual(build_artifacts(self.old, self.out, self.template), previous)
            self.assertEqual(self.snapshot(self.out), previous)
            self.assert_snapshot_fd(old_fd, previous)
            self.assert_snapshot_fd(new_fd, current)

    def test_close_failure_after_publication_reports_committed_build_and_allows_retry(self):
        script = """
import errno
import fcntl
import os
from pathlib import Path
import stat
import sys

from m200 import build_output
from m200.cli import main

also_fail_sync = sys.argv.pop(1) == "sync"
out = Path(sys.argv[-1])
old_target = out.resolve()
flock, close = fcntl.flock, os.close
sync = build_output._sync
lock_files = set()

def published():
    return out.is_symlink() and out.resolve(strict=True) != old_target

def remember_lock(fd, operation):
    flock(fd, operation)
    if stat.S_ISREG(os.fstat(fd).st_mode):
        lock_files.add(fd)

def fail_close(fd):
    close(fd)
    if fd in lock_files:
        lock_files.remove(fd)
        if published():
            raise OSError(errno.EIO, "injected publication lock close error")

def fail_sync(path, **kwargs):
    if also_fail_sync and path == out.parent and published():
        raise OSError(errno.EIO, "injected final publication sync error")
    sync(path, **kwargs)

fcntl.flock = remember_lock
os.close = fail_close
build_output._sync = fail_sync
raise SystemExit(main(sys.argv[1:]))
"""
        for existing, sync_failure in ((False, False), (True, False), (True, True)):
            with self.subTest(existing=existing, sync_failure=sync_failure):
                out = self.root / f"existing-{existing}-sync-failure-{sync_failure}"
                previous = build_artifacts(self.old, out, self.template) if existing else None
                before = out.resolve(strict=True) if existing else None

                failure = subprocess.run(
                    [sys.executable, "-c", script, "sync" if sync_failure else "close",
                     "compile", str(self.sources[1]),
                     "--template", str(TEMPLATE), "-o", str(out)],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(failure.returncode, 1, failure.stderr)
                self.assertFalse(failure.stdout)
                published = out.resolve(strict=True)
                current = self.snapshot(published)
                self.assertNotEqual(published, before)
                self.assertIn("LD %I0.1", (published / "program.il").read_text())
                if existing:
                    self.assertEqual(self.snapshot(before), previous)

                self.assertIn("complete build activated", failure.stderr)
                self.assertIn("injected publication lock close error", failure.stderr)
                if sync_failure:
                    self.assertIn("injected final publication sync error", failure.stderr)

                retry = build_artifacts(self.old, out, self.template)
                self.assertEqual(self.snapshot(out), retry)
                self.assertEqual(self.snapshot(published), current)

    def test_consumed_switch_is_not_queried_after_publication(self):
        readlink, sync = os.readlink, build_output._sync
        for fail_sync in (False, True):
            with self.subTest(fail_sync=fail_sync):
                out = self.root / str(fail_sync)
                previous = build_artifacts(self.old, out, self.template)
                pinned = out.resolve(strict=True)
                old_link = readlink(out)

                def fail_consumed_switch_lookup(path, *args, **kwargs):
                    if Path(path).name.startswith("switch-v2-") and readlink(out) != old_link:
                        raise OSError(errno.EIO, "injected stale switch lookup failure")
                    return readlink(path, *args, **kwargs)

                def sync_after_activation(path, **kwargs):
                    if fail_sync and path == out.parent and readlink(out) != old_link:
                        raise OSError(errno.EIO, "injected final publication sync failure")
                    return sync(path, **kwargs)

                with patch("os.readlink", side_effect=fail_consumed_switch_lookup), patch.object(
                    build_output, "_sync", side_effect=sync_after_activation
                ):
                    if fail_sync:
                        with self.assertRaisesRegex(
                            OSError,
                            "complete build activated.*filesystem sync failed"
                            ".*injected final publication sync failure",
                        ):
                            build_artifacts(self.new, out, self.template)
                    else:
                        current = build_artifacts(self.new, out, self.template)
                        self.assertEqual(self.snapshot(out), current)

                self.assertNotEqual(out.resolve(strict=True), pinned)
                self.assertEqual(self.snapshot(pinned), previous)
                current = self.snapshot(out)
                self.assertNotEqual(current["artifacts"], previous["artifacts"])
                self.assertEqual(build_artifacts(self.new, out, self.template), current)

    def test_sigkill_before_cli_acknowledgement_keeps_pinned_first_build(self):
        script = '''
import builtins
import sys
from m200.cli import main

print_report = builtins.print

def wait_before_report(value, *args, **kwargs):
    if str(value).startswith("{\\n") and kwargs.get("file") is None:
        sys.stderr.write("report ready\\n")
        sys.stderr.flush()
        sys.stdin.read(1)
    return print_report(value, *args, **kwargs)

builtins.print = wait_before_report
raise SystemExit(main(sys.argv[1:]))
'''
        template_arguments = ["--template", str(TEMPLATE), "-o", str(self.out)]
        commands = (
            [sys.executable, "-c", script, "compile", str(self.sources[0]), *template_arguments],
            [sys.executable, "-m", "m200", "compile", str(self.sources[1]), *template_arguments],
        )
        with ExitStack() as readers, subprocess.Popen(
            commands[0], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        ) as first:
            try:
                self.assertTrue(select([first.stderr], [], [], 30)[0], "first writer never reached acknowledgement")
                self.assertEqual(first.stderr.readline(), "report ready\n")
                pinned = self.out.resolve(strict=True)
                previous = self.snapshot(pinned)
                fd = os.open(self.out, os.O_RDONLY | os.O_DIRECTORY)
                readers.callback(os.close, fd)

                # Publication locks must already be released even if stdout is blocked.
                second = subprocess.run(commands[1], capture_output=True, text=True, timeout=30)
                self.assertEqual(second.returncode, 0, second.stderr)
                self.assertIsNone(first.poll())
                current = self.snapshot(self.out)
                self.assertEqual(current, json.loads(second.stdout))
                self.assertNotEqual(current["artifacts"], previous["artifacts"])
                self.assert_snapshot_fd(fd, previous)

                first.kill()
                stdout, stderr = first.communicate(timeout=30)
                self.assertEqual(first.returncode, -signal.SIGKILL, stderr)
                self.assertEqual(stdout, "")
                self.assertEqual(self.snapshot(self.out), current)
                self.assertEqual(self.snapshot(pinned), previous)
                self.assert_snapshot_fd(fd, previous)
            finally:
                if first.poll() is None:
                    first.kill()
                    first.communicate(timeout=30)

    def test_sigkill_leaves_only_complete_active_generations(self):
        reports = {
            True: build_artifacts(self.new, self.root / "candidate-project", self.template),
            False: build_artifacts(self.new, self.root / "candidate-standalone"),
        }
        script = """
import os
from pathlib import Path
import shutil
import signal
import sys
from m200 import build_output
from m200.cli import main

out, phase = Path(sys.argv[1]), sys.argv[2]
replace, write_text = os.replace, Path.write_text
symlink, symlink_to, rmtree = os.symlink, Path.symlink_to, shutil.rmtree
exchange, sync = build_output._rename_publication_entry, build_output._sync
previous = out.resolve()
promoted = False

def kill_writer():
    os.kill(os.getpid(), signal.SIGKILL)

def stop_during_render(path, *args, **kwargs):
    if (path.name, phase) in (("program.il", "render"), ("report.json", "manifest")):
        kill_writer()
    return write_text(path, *args, **kwargs)

def stop_during_publish(source, destination, *args, **kwargs):
    global promoted
    destination = Path(destination)
    result = replace(source, destination, *args, **kwargs)
    if destination.name.startswith("generation-"):
        promoted = True
        if phase == "promote":
            kill_writer()
    return result

def stop_during_exchange(source, destination, *args, **kwargs):
    if phase == "activate":
        kill_writer()
    result = exchange(source, destination, *args, **kwargs)
    if phase == "after":
        kill_writer()
    return result

def stop_during_link(path, *args, **kwargs):
    result = symlink_to(path, *args, **kwargs)
    if phase == "draft-intent" and path.name.startswith("draft-intent-"):
        kill_writer()
    if phase == "marker" and path.name.startswith("switch-"):
        kill_writer()
    return result

def stop_during_first_activation(source, destination, *args, **kwargs):
    first = destination == out.name and kwargs.get("dir_fd") is not None
    if first and phase == "activate":
        kill_writer()
    result = symlink(source, destination, *args, **kwargs)
    if first and phase == "after":
        kill_writer()
    return result

def stop_during_cleanup(path, *args, **kwargs):
    candidate = Path(path)
    if candidate.name.startswith("generation-") and phase == "cleanup":
        (candidate / "program.il").unlink()
        kill_writer()
    result = rmtree(path, *args, **kwargs)
    if candidate.name.startswith("staging-") and phase == "staging-cleaned":
        kill_writer()
    if candidate.name.startswith("generation-") and phase == "cleanup-done":
        kill_writer()
    return result

def fail_during_sync(path, **kwargs):
    if phase == "sync-before" and promoted and out.resolve() == previous:
        raise OSError("injected sync before activation")
    if phase == "sync-after" and path == out.parent and out.resolve() != previous:
        raise OSError("injected sync after activation")
    sync(path, **kwargs)

Path.write_text = stop_during_render
Path.symlink_to = stop_during_link
os.symlink = stop_during_first_activation
os.replace = stop_during_publish
shutil.rmtree = stop_during_cleanup
build_output._rename_publication_entry = stop_during_exchange
build_output._sync = fail_during_sync
raise SystemExit(main(["compile", *sys.argv[3:], "-o", str(out)]))
"""
        def run_worker(out, phase, with_project=True):
            template_args = ["--template", str(TEMPLATE)] if with_project else []
            return subprocess.run(
                [sys.executable, "-c", script, str(out), phase, str(self.sources[1]), *template_args],
                capture_output=True, text=True, timeout=60,
            )

        layouts = [
            ("rebuild", ("render", "manifest", "marker", "promote", "activate", "after")),
            ("add-project", ("activate", "after")),
            ("drop-project", ("activate", "after")),
            ("first", ("draft-intent", "marker", "promote", "staging-cleaned",
                       "activate", "after", "sync-before", "sync-after")),
            ("first-link-deleted", ("after",)),
            ("rebuild-link-deleted", ("after",)),
            ("recovery", ("cleanup", "cleanup-done")),
        ]
        if sys.platform == "darwin" or sys.platform.startswith("linux"):
            layouts.append(("empty", ("promote", "activate", "after", "sync-after")))

        for layout, phases in layouts:
            for phase in phases:
                with self.subTest(layout=layout, phase=phase), ExitStack() as readers:
                    out = self.root / f"{layout}-{phase}"
                    with_project = layout != "drop-project"
                    expected = reports[with_project]
                    self.assertIs(expected["project_generated"], with_project)
                    previous = None
                    if layout in {"rebuild", "rebuild-link-deleted", "recovery", "add-project", "drop-project"}:
                        previous_has_project = layout != "add-project"
                        previous = build_artifacts(self.old, out, self.template if previous_has_project else None)
                        self.assertIs(previous["project_generated"], previous_has_project)
                        old_generation = out.resolve(strict=True)
                        old_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
                        readers.callback(os.close, old_fd)
                    elif layout == "empty":
                        out.mkdir()
                    if layout == "recovery":
                        interrupted = run_worker(out, "promote")
                        self.assertEqual(interrupted.returncode, -signal.SIGKILL, interrupted.stderr)
                        self.assertEqual(self.snapshot(out), previous)
                        orphan, = (path for path in old_generation.parent.glob("generation-*")
                                   if path != old_generation)
                        marker, = old_generation.parent.glob("switch-v2-*")
                        self.assertEqual(os.readlink(marker), str(orphan.relative_to(out.parent)))
                        self.assertEqual(self.snapshot(orphan), expected)
                    worker = run_worker(out, phase, with_project)
                    self.assertEqual(worker.returncode, 1 if phase.startswith("sync-") else -signal.SIGKILL,
                                     worker.stderr)
                    committed = phase in {"after", "sync-after"}
                    if phase == "sync-after":
                        self.assertIn("complete build activated", worker.stderr)
                        self.assertIn("injected sync after activation", worker.stderr)
                    elif phase == "sync-before":
                        self.assertIn("injected sync before activation", worker.stderr)
                        self.assertNotIn("complete build activated", worker.stderr)
                    if committed or previous is not None:
                        self.assertEqual(self.snapshot(out), expected if committed else previous)
                    elif layout == "empty":
                        self.assertTrue(out.is_dir())
                        self.assertFalse(out.is_symlink())
                        self.assertEqual(list(out.iterdir()), [])
                    else:
                        self.assertFalse(out.exists())
                        self.assertFalse(out.is_symlink())
                    if phase in {"draft-intent", "staging-cleaned"}:
                        store_name = hashlib.sha256(os.fsencode(out.name)).hexdigest()
                        store = out.parent / ".m200-builds" / store_name
                        self.assertEqual(list(store.glob("staging-*")), [])
                    if phase == "draft-intent":
                        intent, = store.glob("draft-intent-*")
                        temporary = store / os.readlink(intent)
                        self.assertFalse(temporary.exists())
                        self.assertEqual(list(store.glob("generation-*")), [])
                    if phase == "staging-cleaned":
                        candidate, = store.glob("generation-*")
                        marker, = store.glob("switch-v2-*")
                        self.assertEqual(os.readlink(marker), str(candidate.relative_to(out.parent)))
                        self.assertEqual(self.snapshot(candidate), expected)
                    if layout == "recovery":
                        self.assertTrue(marker.is_symlink())
                        self.assertEqual(orphan.exists(), phase == "cleanup")
                        self.assertFalse((orphan / "program.il").exists())
                    pinned = None
                    if committed:
                        pinned = out.resolve(strict=True)
                        pinned_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
                        readers.callback(os.close, pinned_fd)
                    if layout.endswith("-link-deleted"):
                        out.unlink()
                        self.assertFalse(out.exists())
                    build_artifacts(self.new, out, self.template if with_project else None)
                    self.assertEqual(self.snapshot(out), expected)
                    if pinned is not None:
                        self.assertNotEqual(out.resolve(strict=True), pinned)
                        self.assertEqual(self.snapshot(pinned), expected)
                        self.assert_snapshot_fd(pinned_fd, expected)
                    if previous is not None:
                        self.assertEqual(self.snapshot(old_generation), previous)
                        self.assert_snapshot_fd(old_fd, previous)
                    store = out.resolve(strict=True).parent
                    possibly_published = committed or (layout, phase) == ("first", "activate")
                    publications = [self.snapshot(path) for path in store.glob("generation-*")]
                    self.assertEqual(
                        len(publications),
                        1 + int(previous is not None) + int(possibly_published),
                    )
                    self.assertFalse(any(path.is_symlink() for path in store.glob("switch-*")))
                    self.assertEqual(list(store.glob("staging-*")), [])
                    self.assertEqual(list(store.glob("draft-intent-*")), [])


if __name__ == "__main__":
    unittest.main()
