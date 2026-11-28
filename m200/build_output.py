"""Publish a complete set of artifacts with a single directory entry change."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import errno
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import unicodedata
from uuid import UUID, uuid4

from .jsonio import loads
from .model import fail


STORAGE_NAME = ".m200-builds"
PERMISSION_PROBE_PREFIX = ".m200-permissions-"
PERMISSION_PROBE_NAME = re.compile(re.escape(PERMISSION_PROBE_PREFIX) + r"([a-f0-9]{32})")
PROBE_INTENT_PREFIX = ".m200-probe-intent-"
PROBE_INTENT_NAME = re.compile(re.escape(PROBE_INTENT_PREFIX) + r"([a-f0-9]{32})")
ACL_PROBE_PREFIX = ".m200-permissions-acl-"
ACL_PROBE_NAME = re.compile(re.escape(ACL_PROBE_PREFIX) + r"([a-f0-9]{32})")
ACL_PROBE_UNAVAILABLE = {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EACCES, errno.EPERM}
DRAFT_INTENT_PREFIX = "draft-intent-"
DRAFT_INTENT_NAME = re.compile(re.escape(DRAFT_INTENT_PREFIX) + r"([a-f0-9]{32})")
SWITCH_EXCHANGE_NAME = re.compile(r"switch-v3-([a-f0-9]{32})-([a-f0-9]+-[a-f0-9]+)-([a-f0-9]+-[a-f0-9]+)")


def _check_artifacts(directory, allowed, *, staged=False, allow_empty=False,
                     expected_manifest_sha256=None, directory_fd=None):
    def artifact_version(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def read_artifact(name):
        if directory_fd is None:
            return (directory / name).read_bytes()
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(name, flags, dir_fd=directory_fd), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                fail("output contains files not owned by this compiler; choose another directory")
            return stream.read()

    label = "staged build" if staged else "active build"
    files = ({path.name for path in directory.iterdir()} if directory_fd is None
             else set(os.listdir(directory_fd)))
    if not files <= allowed:
        fail("output contains files not owned by this compiler; choose another directory")
    versions = None
    if directory_fd is None:
        invalid = any((directory / name).is_symlink() or not (directory / name).is_file() for name in files)
    else:
        metadata = {name: os.stat(name, dir_fd=directory_fd, follow_symlinks=False) for name in files}
        invalid = any(not stat.S_ISREG(info.st_mode) for info in metadata.values())
        versions = {name: artifact_version(info) for name, info in metadata.items()}
    if invalid:
        fail("output contains files not owned by this compiler; choose another directory")
    if not files and allow_empty:
        return
    if "report.json" not in files:
        fail(f"{label} is incomplete: missing report.json")
    manifest = read_artifact("report.json")
    manifest_sha256 = hashlib.sha256(manifest).hexdigest()
    if expected_manifest_sha256 is not None and manifest_sha256 != expected_manifest_sha256:
        fail(f"{label} artifact hash mismatch for report.json")
    report = loads(manifest.decode("utf-8"))
    if not isinstance(report, dict) or report.get("tool") != "m200-cpp":
        fail("output report is not owned by this compiler")
    owned = report.get("artifacts")
    if not isinstance(owned, dict) or any(
        not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
        for digest in owned.values()
    ):
        fail(f"invalid {label} artifact manifest")
    project_generated = report.get("project_generated")
    if type(project_generated) is not bool:
        fail(f"invalid {label} manifest: project_generated must be boolean")
    required = allowed - {"report.json"}
    if not project_generated:
        required -= {"program.smbp"}
    contents = files - {"report.json"}
    missing = required - contents
    if missing:
        fail(f"{label} is incomplete: missing " + ", ".join(sorted(missing)))
    if contents != required or owned.keys() != required:
        fail(f"{label} files and manifest do not match the expected artifact set")
    for name in sorted(required):
        if hashlib.sha256(read_artifact(name)).hexdigest() != owned[name]:
            fail(f"{label} artifact hash mismatch for {name}")
    if versions is not None:
        for name, before in sorted(versions.items()):
            try:
                after = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                fail(f"{label} artifact changed while being verified: {name}")
            if artifact_version(after) != before:
                fail(f"{label} artifact changed while being verified: {name}")
        if set(os.listdir(directory_fd)) != files:
            fail(f"{label} artifact set changed while being verified")
    return manifest_sha256


def _is_masked_output_link(link):
    # Earlier Darwin writers could publish a symlink with its owner-read
    # bit cleared by the umask. The other permission bits can vary.
    return (sys.platform == "darwin" and link is not None and stat.S_ISLNK(link.st_mode)
            and stat.S_IMODE(link.st_mode) & ~0o377 == 0 and link.st_uid == os.geteuid() and link.st_nlink == 1)


def _masked_output_target(out, store, link):
    if not _is_masked_output_link(link):
        return None
    # The kernel still follows the link even when it denies readlink().
    try:
        target = out.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISDIR(target.st_mode) or target.st_uid != link.st_uid:
        return None
    for candidate in store.glob("generation-*"):
        if (re.fullmatch(r"generation-[a-f0-9]{32}", candidate.name)
                and link.st_size == len(os.fsencode(candidate.relative_to(out.parent)))
                and os.path.samestat(candidate.lstat(), target)):
            if not os.path.samestat(out.lstat(), link):
                fail("active build output changed during compilation")
            return candidate
    return None


def _active_directory(out, store):
    try:
        entry = out.lstat()
    except FileNotFoundError:
        return None, None
    if stat.S_ISLNK(entry.st_mode):
        try:
            target = out.parent / os.readlink(out)
        except PermissionError:
            target = _masked_output_target(out, store, entry)
            if target is None:
                raise
        if (
            target.parent != store
            or not target.name.startswith("generation-")
            or target.is_symlink()
            or not target.is_dir()
        ):
            fail("output symlink is not owned by this compiler; choose another directory")
        return target, entry
    if stat.S_ISDIR(entry.st_mode):
        return out, entry
    fail("output contains files not owned by this compiler; choose another directory")


def _link_points_to(path, target, *, dir_fd=None):
    try:
        return os.readlink(path, dir_fd=dir_fd) == os.fspath(target)
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.EINVAL):
            raise
        return False


def _generation_is_public(out, target, generation, previous_entry):
    try:
        return _link_points_to(out, target)
    except PermissionError:
        if not _is_masked_output_link(previous_entry):
            raise
        try:
            return os.path.samestat(out.stat(), generation.lstat())
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            # An unreadable and unverifiable link might select the candidate.
            return True


def _canonical_entry(out):
    try:
        info = out.lstat()
    except FileNotFoundError:
        return out
    # Match the directory entry itself, never the destination of a symlink.
    # APFS may resolve case and Unicode aliases to an existing build.
    matches = []
    with os.scandir(out.parent) as entries:
        for entry in entries:
            if entry.name == out.name:
                return out
            if entry.inode() == info.st_ino:
                candidate = entry.stat(follow_symlinks=False)
                if (candidate.st_dev, candidate.st_ino) == (info.st_dev, info.st_ino):
                    matches.append(entry.name)
    if not matches:
        return out
    if len(matches) > 1:
        # Hard links share inode identity. Compare the names before deciding
        # which actual entry the supplied spelling names on this filesystem.
        normalized = unicodedata.normalize("NFD", out.name).casefold()
        matches = [name for name in matches if unicodedata.normalize("NFD", name).casefold() == normalized]
        if len(matches) != 1:
            fail("output name has ambiguous aliases; use its exact spelling")
    return out.with_name(matches[0])


def _read_build_identity(path):
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        with path.open("rb") as stream:
            document = loads(stream.read(20_000_001).decode("utf-8"))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def _incomplete_legacy_build(directory, program, allowed):
    # The previous publisher could be stopped between individual renames.
    # Recognize its partial output only in a dedicated artifact directory.
    if not (directory / "program.il").is_file():
        return False
    try:
        if any(path.name not in allowed or path.is_symlink() or not path.is_file()
               for path in directory.iterdir()):
            return False
    except PermissionError:
        return False
    identity = _read_build_identity(program)
    return (identity.get("format") in ("m200-cpp-il-v1", "m200-cpp-il-v2")
            and identity.get("target") == "TM200CE40T"
            and isinstance(identity.get("rungs"), list))


def _reject_legacy_descendant(parent, allowed):
    for directory in (parent, *parent.parents):
        # The old publisher could install the report before the program.
        report = _read_build_identity(directory / "report.json")
        program = directory / "program.m200.json"
        if report.get("tool") == "m200-cpp" or (
            program.is_file() and _incomplete_legacy_build(directory, program, allowed)
        ):
            fail("output is inside an existing compiler build; choose another directory")


def _reserve_output_name(out, storage):
    # Before a first build has a public directory entry, record its name on
    # the same filesystem so a retry through another spelling finds its draft.
    names = storage / "output-names"
    _prepare_private_directory(names, "compiler output name index is a symlink; choose another output directory")
    entry = names / out.name
    entry.mkdir(exist_ok=True)
    if entry.is_symlink():
        fail("compiler output name reservation is a symlink; choose another output directory")
    _sync(names)
    return out.with_name(_canonical_entry(entry).name)


def _sync(directory, *, fd=None):
    if fd is not None:
        os.fsync(fd)
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _add_owner_access(path, info, required, *, dir_fd=None):
    mode = stat.S_IMODE(info.st_mode)
    if info.st_uid != os.geteuid() or mode & required == required:
        return False
    os.chmod(path, mode | required, dir_fd=dir_fd,
             follow_symlinks=os.chmod not in os.supports_follow_symlinks)
    return True


def _prepare_private_directory(path, symlink_error, *, dir_fd=None):
    if dir_fd is None:
        path.mkdir(exist_ok=True)
        entry = path
    else:
        _require_directory_identity(path.parent, dir_fd)
        entry = path.name
        try:
            os.mkdir(entry, dir_fd=dir_fd)
        except FileExistsError:
            pass
    info = os.stat(entry, dir_fd=dir_fd, follow_symlinks=False)
    if stat.S_ISLNK(info.st_mode):
        fail(symlink_error)
    if stat.S_ISDIR(info.st_mode):
        # A restrictive umask can leave even a just-created store inaccessible.
        _add_owner_access(entry, info, stat.S_IRWXU, dir_fd=dir_fd)


def _open_private_lock(path):
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    try:
        return os.open(path, flags, 0o666)
    except PermissionError:
        info = path.lstat()
        if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == 0
                and _add_owner_access(path, info, stat.S_IRUSR | stat.S_IWUSR)):
            raise
        return os.open(path, flags, 0o666)


def _discard_staging(path, allowed):
    def restore_mode(directory, original):
        try:
            current = directory.lstat()
        except FileNotFoundError:
            return
        if os.path.samestat(current, original):
            os.chmod(directory, stat.S_IMODE(original.st_mode),
                     follow_symlinks=os.chmod not in os.supports_follow_symlinks)

    def entries(directory):
        with os.scandir(directory) as children:
            return {child.name: child.stat(follow_symlinks=False) for child in children}

    with ExitStack() as permissions:
        def inspect(directory):
            try:
                return entries(directory)
            except PermissionError:
                original = directory.lstat()
                if (not stat.S_ISDIR(original.st_mode)
                        or not _add_owner_access(directory, original, stat.S_IRUSR | stat.S_IXUSR)):
                    raise
                permissions.callback(restore_mode, directory, original)
                return entries(directory)

        # Only remove authenticated drafts with the compiler's directory layout.
        children = inspect(path)
        if children:
            if children.keys() != {"artifacts"} or not stat.S_ISDIR(children["artifacts"].st_mode):
                return False
            artifacts_directory = path / "artifacts"
            artifacts = inspect(artifacts_directory)
            if any(not stat.S_ISREG(artifacts[name].st_mode) for name in artifacts.keys() & allowed):
                return False
            unknown = artifacts.keys() - allowed
            if unknown:
                if len(unknown) != 1 or "program.smbp" not in allowed:
                    return False
                candidate, = unknown
                info = artifacts[candidate]
                if (not re.fullmatch(r"\.m200-candidate-[a-z0-9_]{8}", candidate)
                        or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()):
                    return False
                files = inspect(artifacts_directory / candidate)
                if files:
                    if files.keys() != {"candidate.smbp"}:
                        return False
                    info = files["candidate.smbp"]
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                        return False
        shutil.rmtree(path)
        return True


def _retire_staging(intent, directory, allowed):
    try:
        info = directory.lstat()
    except FileNotFoundError:
        pass
    else:
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or not _discard_staging(directory, allowed)):
            return
    # Persist directory removal before removing the ownership record.
    _sync(directory.parent)
    intent.unlink()


def _lock_directory(path, locks, fcntl, *, dir_fd=None):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            fail(f"output parent changed before publication: {path}")
        raise
    locks.callback(os.close, fd)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _matches_directory_identity(path, fd):
    try:
        return os.path.samestat(path.lstat(), os.fstat(fd))
    except FileNotFoundError:
        return False


def _require_directory_identity(path, fd):
    if not _matches_directory_identity(path, fd):
        fail(f"output parent changed before publication: {path}")


def _sync_existing_directory_entry(fd):
    # A compiler writer needs read and write access to create an entry here.
    if not os.access(os.pardir, os.R_OK | os.W_OK, dir_fd=fd):
        return
    enclosing_fd = os.open(os.pardir, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
    try:
        if os.fstat(enclosing_fd).st_dev == os.fstat(fd).st_dev:
            os.fsync(enclosing_fd)
    finally:
        os.close(enclosing_fd)


def _parent_creation_mask():
    # Read the inherited mask in a separate interpreter. Changing it here,
    # even briefly, could change permissions on another thread's files.
    try:
        child = subprocess.run(
            [sys.executable, "-I", "-S", "-c", "import os; print(os.umask(0) & 0o777)"],
            capture_output=True, text=True, timeout=5,
        )
    except subprocess.TimeoutExpired:
        fail("could not read the file-creation mask before creating an output parent")
    value = child.stdout.strip()
    if child.returncode or not re.fullmatch(r"[0-9]{1,3}", value) or int(value) > 0o777:
        fail("could not read the file-creation mask before creating an output parent")
    return int(value)


def _darwin_probe_acl(fd):
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    pointer = ctypes.c_void_p
    for name, result, parameters in (
        ("pthread_fchdir_np", ctypes.c_int, [ctypes.c_int]),
        ("acl_from_text", pointer, [ctypes.c_char_p]),
        ("acl_get_link_np", pointer, [ctypes.c_char_p, ctypes.c_int]),
        ("acl_to_text", pointer, [pointer, pointer]),
        ("acl_free", ctypes.c_int, [pointer]),
        ("filesec_init", pointer, []),
        ("filesec_set_property", ctypes.c_int, [pointer, ctypes.c_int, pointer]),
        ("filesec_free", None, [pointer]),
        ("mkdirx_np", ctypes.c_int, [ctypes.c_char_p, pointer]),
    ):
        try:
            function = getattr(libc, name)
        except AttributeError:
            raise OSError(errno.ENOSYS, f"Darwin permission probe API unavailable: {name}") from None
        function.restype, function.argtypes = result, parameters
    # Both ACL calls take paths. Confine the descriptor-relative working
    # directory to the dedicated worker thread, even for embedded callers.
    if libc.pthread_fchdir_np(fd) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return libc


def _create_darwin_permission_probe(fd, probe, nonce):
    import ctypes

    def create():
        libc = _darwin_probe_acl(fd)
        with ExitStack() as resources:
            marker = f"!#acl 1\nuser:{UUID(nonce)}:::allow:\n".encode()
            acl = libc.acl_from_text(marker)
            if acl is not None:
                resources.callback(libc.acl_free, acl)
                security = libc.filesec_init()
                if security is not None:
                    resources.callback(libc.filesec_free, security)
                    mode = ctypes.c_ushort(0o777)
                    acl_pointer = ctypes.c_void_p(acl)
                    # FILESEC_MODE and FILESEC_ACL. The marker grants no
                    # permissions and APFS still applies the inherited ACL.
                    if (
                        libc.filesec_set_property(security, 4, ctypes.byref(mode)) == 0
                        and libc.filesec_set_property(security, 5, ctypes.byref(acl_pointer)) == 0
                        and libc.mkdirx_np(os.fsencode(probe), security) == 0
                    ):
                        return
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), probe)

    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(create).result()


def _matches_darwin_probe_acl(fd, probe, nonce):
    import ctypes

    def matches():
        libc = _darwin_probe_acl(fd)
        with ExitStack() as resources:
            acl = libc.acl_get_link_np(os.fsencode(probe), 0x100)  # ACL_TYPE_EXTENDED
            if acl is None:
                return False
            resources.callback(libc.acl_free, acl)
            description = libc.acl_to_text(acl, None)
            if description is None:
                return False
            resources.callback(libc.acl_free, description)
            entries = ctypes.string_at(description).splitlines()
            marker = f"user:{UUID(nonce)}:::allow".encode().upper()
            return len(entries) > 1 and entries[1].upper() == marker

    with ThreadPoolExecutor(max_workers=1) as worker:
        return worker.submit(matches).result()


def _require_creatable_parent(mask, fd):
    if not mask & stat.S_IRWXU:
        return
    # A directory created at this parent can inherit an ACL that grants
    # access despite the mask. Probe the same directory creation policy
    # under a private name; a crash can never strand the requested name.
    nonce = uuid4().hex
    probe = PERMISSION_PROBE_PREFIX + nonce
    marker = PROBE_INTENT_PREFIX + nonce
    try:
        os.symlink(probe, marker, dir_fd=fd)
    except PermissionError:
        # An ACL can allow creating subdirectories while denying symlinks.
        marker = None
        probe = ACL_PROBE_PREFIX + nonce
    try:
        if marker is not None:
            os.fsync(fd)
        if marker is None and sys.platform == "darwin":
            try:
                _create_darwin_permission_probe(fd, probe, nonce)
            except OSError as error:
                if error.errno not in ACL_PROBE_UNAVAILABLE:
                    raise
                # This filesystem may support mkdir without installing an
                # explicit ACL. Keep the probe outside heuristic recovery.
                os.mkdir(probe, dir_fd=fd)
        else:
            os.mkdir(probe, dir_fd=fd)
    except OSError:
        if marker is not None:
            os.unlink(marker, dir_fd=fd)
        raise
    try:
        options = {"effective_ids": True} if os.access in os.supports_effective_ids else {}
        accessible = os.access(probe, os.R_OK | os.W_OK | os.X_OK, dir_fd=fd, **options)
    finally:
        os.rmdir(probe, dir_fd=fd)
        if marker is not None:
            os.fsync(fd)
            os.unlink(marker, dir_fd=fd)
    if not accessible:
        fail(f"file-creation mask {mask:04o} prevents access to a new output parent; "
             "use an existing writable parent or adjust the mask")


def _matches_owned_link(path, target, *, dir_fd=None, repair=True):
    target = os.fspath(target)
    try:
        info = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISLNK(info.st_mode) or info.st_uid != os.geteuid():
        return False
    try:
        return _link_points_to(path, target, dir_fd=dir_fd)
    except PermissionError:
        mode = stat.S_IMODE(info.st_mode)
        if (not repair or mode & stat.S_IRUSR or info.st_nlink != 1 or info.st_size != len(os.fsencode(target))
                or os.chmod not in os.supports_follow_symlinks):
            return False
        # Darwin applies the umask to the symlink itself.
        os.chmod(path, mode | stat.S_IRUSR, dir_fd=dir_fd, follow_symlinks=False)
        try:
            return _link_points_to(path, target, dir_fd=dir_fd)
        finally:
            os.chmod(path, mode, dir_fd=dir_fd, follow_symlinks=False)


def _discard_abandoned_permission_probes(fd, *, legacy=False):
    # Probe creation and recovery both hold this inode's lock.
    entries = set(os.listdir(fd))
    for name in entries:
        intent = PROBE_INTENT_NAME.fullmatch(name)
        acl_probe = ACL_PROBE_NAME.fullmatch(name) if sys.platform == "darwin" else None
        old_probe = PERMISSION_PROBE_NAME.fullmatch(name) if legacy else None
        if intent:
            marker, probe = name, PERMISSION_PROBE_PREFIX + intent[1]
        elif acl_probe or (old_probe and PROBE_INTENT_PREFIX + old_probe[1] not in entries):
            marker, probe = None, name
        else:
            continue
        try:
            if marker is not None and not _matches_owned_link(marker, probe, dir_fd=fd):
                continue
            try:
                info = os.stat(probe, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                    continue
                if acl_probe and not _matches_darwin_probe_acl(fd, probe, acl_probe[1]):
                    continue
                if old_probe and marker is None and info.st_mode & stat.S_IRWXU == stat.S_IRWXU:
                    continue
                os.rmdir(probe, dir_fd=fd)
            if marker is not None:
                # Make removal of the probe durable before retiring its intent.
                os.fsync(fd)
                os.unlink(marker, dir_fd=fd)
        except OSError as error:
            # Concurrent changes or contents keep the entry outside recovery.
            if acl_probe and error.errno in ACL_PROBE_UNAVAILABLE:
                continue
            if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ENOTEMPTY, errno.EEXIST):
                raise


def _lock_output_parent(parent, locks, fcntl, allowed):
    # Hold the inode that could be exchanged by a competing legacy publisher
    # before making any directory entry under that parent.
    missing = []
    directory = parent
    while not directory.is_dir():
        if directory.exists():
            fail(f"output parent is not a directory: {directory}")
        missing.append(directory.name)
        directory = directory.parent
    fd = _lock_directory(directory, locks, fcntl)
    _require_directory_identity(directory, fd)
    _reject_legacy_descendant(directory, allowed)
    if directory != directory.parent and not (directory / STORAGE_NAME).exists():
        # A previous writer could have stopped after creating this directory.
        # Its parent entry must be synced before creating storage or descendants.
        _sync_existing_directory_entry(fd)
    mask = None
    for name in reversed(missing):
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            _discard_abandoned_permission_probes(fd)
            if mask is None:
                mask = _parent_creation_mask()
            _require_creatable_parent(mask, fd)
            try:
                os.mkdir(name, dir_fd=fd)
            except FileExistsError:
                pass
        # An entry created while we waited for the lock can still need sync.
        os.fsync(fd)
        fd = _lock_directory(name, locks, fcntl, dir_fd=fd)
        directory = directory / name
        _require_directory_identity(directory, fd)
        _reject_legacy_descendant(directory, allowed)
    _require_directory_identity(parent, fd)
    return fd


def _rename_publication_entry(link, out, *, source_fd, destination_fd, exclusive=False):
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    source, destination = os.fsencode(link.name), os.fsencode(out.name)
    # Darwin RENAME_EXCL, Darwin RENAME_SWAP, or Linux RENAME_EXCHANGE.
    flag = 4 if exclusive else 2
    if sys.platform == "darwin" and hasattr(libc, "renameatx_np"):
        rename = libc.renameatx_np
    elif not exclusive and sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        rename = libc.renameat2
    elif exclusive:
        fail("cannot atomically publish a readable output symlink; adjust the file-creation mask")
    else:
        fail("atomic replacement of an existing build entry is unavailable; choose a new output path")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    result = rename(source_fd, source, destination_fd, destination, flag)
    if result:
        code = ctypes.get_errno()
        action = "activate" if exclusive else "replace"
        raise OSError(code, f"cannot atomically {action} {out}: {os.strerror(code)}")


def _entry_identity(info):
    return f"{info.st_dev:x}-{info.st_ino:x}"


def _recover_publication_state(out, store, allowed, active):
    retained = []
    for path in store.iterdir():
        draft_marker = DRAFT_INTENT_NAME.fullmatch(path.name)
        if draft_marker:
            directory = store / f"staging-{draft_marker[1]}"
            if _matches_owned_link(path, directory.name):
                _retire_staging(path, directory, allowed)
            continue

        marker = re.fullmatch(r"switch-(v2-)?([a-f0-9]{32})", path.name)
        exchange_marker = SWITCH_EXCHANGE_NAME.fullmatch(path.name)
        if exchange_marker:
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            except PermissionError:
                retained.append(str(path))
                continue
            identity = _entry_identity(info)
            if not stat.S_ISLNK(info.st_mode) or identity not in exchange_marker.groups()[1:]:
                retained.append(str(path))
                continue
            if identity == exchange_marker[2]:
                # Only the old link moved. Its generation remains available.
                path.unlink()
                continue
            abandoned = store / f"generation-{exchange_marker[1]}"
            may_remove_generation = True
        elif marker:
            abandoned = store / f"generation-{marker[2]}"
            may_remove_generation = marker[1] is not None
        else:
            continue

        try:
            matches = _matches_owned_link(path, abandoned.relative_to(out.parent), repair=may_remove_generation)
        except PermissionError:
            if may_remove_generation and not exchange_marker:
                raise
            matches = False
        if not matches:
            # An unversioned switch can be a foreign entry retained by a rollback.
            if exchange_marker or (
                not may_remove_generation and not abandoned.is_symlink() and abandoned.is_dir()
            ):
                retained.append(str(path))
            continue
        if (may_remove_generation and abandoned != active
                and not abandoned.is_symlink() and abandoned.is_dir()):
            shutil.rmtree(abandoned)
        path.unlink()
    return sorted(retained)


def _exchange_legacy(link, out, *, source_fd, destination_fd):
    """Exchange a legacy directory with the new link without a visibility gap."""
    _rename_publication_entry(link, out, source_fd=source_fd, destination_fd=destination_fd)


def _finish_publication(out, store, target, generation_info, locks, *, parent_fd, store_fd,
                        allowed, expected_manifest_sha256):
    failures = []
    for directory, fd in ((out.parent, parent_fd), (store, store_fd)):
        try:
            _sync(directory, fd=fd)
        except OSError as error:
            failures.append((f"filesystem sync failed for {directory}", error))
    verification_failed = False
    try:
        try:
            generation_fd = os.open(target.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=store_fd)
        except OSError as error:
            if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise OSError("output generation changed during publication") from error
            raise
        try:
            if not os.path.samestat(os.fstat(generation_fd), generation_info):
                raise OSError("output generation changed during publication")
            _check_artifacts(store / target.name, allowed, expected_manifest_sha256=expected_manifest_sha256,
                             directory_fd=generation_fd)
        finally:
            os.close(generation_fd)
        if not _matches_directory_identity(out.parent, parent_fd):
            raise OSError("output parent changed during publication")
        if not _matches_directory_identity(store, store_fd):
            raise OSError("output storage changed during publication")
        if not _link_points_to(out.name, target, dir_fd=parent_fd):
            raise OSError("output entry changed during publication")
        try:
            current = os.stat(target.name, dir_fd=store_fd, follow_symlinks=False)
        except FileNotFoundError as error:
            raise OSError("output generation changed during publication") from error
        if not stat.S_ISDIR(current.st_mode) or not os.path.samestat(current, generation_info):
            raise OSError("output generation changed during publication")
    except (OSError, ValueError) as error:
        verification_failed = True
        failures.insert(0, ("publication verification failed", error))
    try:
        # Drain the lock callbacks once. A failed close may already have
        # released its descriptor and must not be retried.
        locks.close()
    except OSError as error:
        failures.append(("publication lock release failed", error))
    if failures:
        details = ", and ".join(f"{action}: {str(error).removeprefix('M200-E: ')}" for action, error in failures)
        status = (f"could not confirm build at {out}" if verification_failed
                  else f"complete build activated at {out}")
        raise OSError(f"{status}. {details}") from failures[0][1]


@contextmanager
def stage_build(output, allowed, *, rendered_hashes=None, retained_output_entries=None):
    """Activate a complete generation after checking the writer's hashes, when supplied."""
    try:
        import fcntl
    except ImportError:
        fail("atomic build publication requires a POSIX filesystem and file locking")

    out = Path(output)
    if out.name in {"", ".."}:
        fail("choose a named build output directory")
    if out.name.casefold() == STORAGE_NAME:
        fail(f"choose an output name other than {STORAGE_NAME}")
    try:
        out = out.parent.resolve() / out.name
    except RuntimeError:
        fail("output parent contains a symbolic link loop")
    if any(part.casefold() == STORAGE_NAME for part in out.parent.parts):
        fail("output is inside compiler managed build storage; choose another directory")
    with ExitStack() as locks:
        parent_fd = _lock_output_parent(out.parent, locks, fcntl, allowed)
        storage = out.parent / STORAGE_NAME
        _prepare_private_directory(
            storage, "compiler build storage is a symlink; choose another output directory", dir_fd=parent_fd
        )
        os.fsync(parent_fd)
        _require_directory_identity(out.parent, parent_fd)
        fd = _open_private_lock(storage / "lock")
        locks.callback(os.close, fd)
        # Serialize writers before resolving aliases, even for a first build.
        fcntl.flock(fd, fcntl.LOCK_EX)
        _require_directory_identity(out.parent, parent_fd)
        out = _canonical_entry(out)
        try:
            out.lstat()
        except FileNotFoundError:
            out = _reserve_output_name(out, storage)
        store = storage / hashlib.sha256(os.fsencode(out.name)).hexdigest()
        _prepare_private_directory(store, "compiler build storage is a symlink; choose another output directory")
        store_fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        locks.callback(os.close, store_fd)
        _require_directory_identity(out.parent, parent_fd)
        _require_directory_identity(store, store_fd)
        _sync(storage)
        active, active_entry = _active_directory(out, store)
        legacy = None
        if active == out:
            legacy_fd = _lock_directory(out, locks, fcntl)
            _require_directory_identity(out, legacy_fd)
            _discard_abandoned_permission_probes(legacy_fd, legacy=True)
            legacy = os.fstat(legacy_fd)
        active_manifest = None
        if active is not None:
            active_manifest = _check_artifacts(active, allowed, allow_empty=active == out)
        retained = _recover_publication_state(out, store, allowed, active)
        if retained_output_entries is not None:
            retained_output_entries.extend(retained)

        generation_id = uuid4().hex
        temporary = store / f"staging-{generation_id}"
        intent = store / f"{DRAFT_INTENT_PREFIX}{generation_id}"
        with ExitStack() as staging:
            intent.symlink_to(temporary.name, target_is_directory=True)
            staging.callback(_retire_staging, intent, temporary, allowed)
            _sync(store)
            try:
                temporary.mkdir(mode=0o700)
            except FileExistsError:
                # An existing directory was never created by this writer.
                staging.pop_all()
                intent.unlink()
                raise
            draft = temporary / "artifacts"
            draft.mkdir()
            yield draft
            expected_manifest = rendered_hashes["report.json"] if rendered_hashes is not None else None
            draft_manifest = _check_artifacts(
                draft, allowed, staged=True, expected_manifest_sha256=expected_manifest
            )
            for artifact in draft.iterdir():
                _sync(artifact)
            _sync(draft)
            generation = store / f"generation-{generation_id}"
            target = generation.relative_to(out.parent)
            switch = store / f"switch-v2-{generation_id}"
            activated = False
            try:
                # A v2 marker authorizes cleanup only until a generation
                # could first become visible to a reader.
                switch.symlink_to(target, target_is_directory=True)
                switch_info = switch.lstat()
                needs_owner_read = not switch_info.st_mode & stat.S_IRUSR
                if needs_owner_read:
                    if (not stat.S_ISLNK(switch_info.st_mode) or switch_info.st_nlink != 1
                            or os.chmod not in os.supports_follow_symlinks
                            or not _add_owner_access(switch, switch_info, stat.S_IRUSR)):
                        fail("cannot make the output symlink readable; adjust the file-creation mask")
                _sync(store)
                os.replace(draft, generation)
                _sync(store)
                # The promoted draft has left an empty staging directory.
                # Finish its cleanup before the public entry can change.
                staging.close()
                if intent.is_symlink():
                    fail("compiler staging directory has unexpected contents")
                _require_directory_identity(out.parent, parent_fd)
                current, _ = _active_directory(out, store)
                if current != active:
                    fail("active build output changed during compilation")
                if current is not None and active_manifest != _check_artifacts(
                    current, allowed, allow_empty=current == out
                ):
                    fail("active build manifest changed during compilation")
                generation_info = os.stat(generation.name, dir_fd=store_fd, follow_symlinks=False)
                if not stat.S_ISDIR(generation_info.st_mode):
                    fail("output generation changed during publication")
                if draft_manifest != _check_artifacts(generation, allowed, staged=True):
                    fail("staged build manifest changed during publication")
                if current is not None and not os.path.samestat(out.lstat(), active_entry):
                    fail("active build output changed during compilation")
                if current is None and needs_owner_read:
                    # Install the readable link without exposing a masked
                    # one or replacing a competing destination.
                    _rename_publication_entry(switch, out, source_fd=store_fd, destination_fd=parent_fd,
                                              exclusive=True)
                elif current is None:
                    # The final name may have appeared since our last check.
                    # Retire the marker before exclusive creation so a removed
                    # public link cannot make an observed generation look
                    # abandoned. A crash in this gap retains the complete
                    # generation privately. Only the public link selects it.
                    os.unlink(switch.name, dir_fd=store_fd)
                    os.fsync(store_fd)
                    os.symlink(target, out.name, target_is_directory=True, dir_fd=parent_fd)
                else:
                    if legacy is None:
                        old_identity = _entry_identity(active_entry)
                        new_identity = _entry_identity(switch_info)
                        exchange_switch = store / f"switch-v3-{generation_id}-{old_identity}-{new_identity}"
                        os.rename(switch.name, exchange_switch.name, src_dir_fd=store_fd, dst_dir_fd=store_fd)
                        switch = exchange_switch
                        os.fsync(store_fd)
                        exchange = _rename_publication_entry
                        expected = active_entry
                        operation = "activation"
                    else:
                        exchange = _exchange_legacy
                        expected = legacy
                        operation = "migration"
                    exchange(switch, out, source_fd=store_fd, destination_fd=parent_fd)
                    activated = True
                    _require_directory_identity(out.parent, parent_fd)
                    _require_directory_identity(store, store_fd)
                    try:
                        moved = os.stat(switch.name, dir_fd=store_fd, follow_symlinks=False)
                    except OSError as error:
                        raise OSError(
                            f"complete build activated at {out}, but the previous entry "
                            f"could not be verified at {switch}: {error}"
                        ) from error
                    if (not os.path.samestat(moved, expected)
                            or stat.S_IFMT(moved.st_mode) != stat.S_IFMT(expected.st_mode)):
                        # Reversing the exchange puts the candidate link back
                        # in storage. Retire the v2 cleanup authority first,
                        # since a reader could already have opened the build.
                        displaced = switch
                        rollback = store / f"switch-{generation_id}"
                        try:
                            os.replace(displaced.name, rollback.name, src_dir_fd=store_fd, dst_dir_fd=store_fd)
                            displaced = rollback
                            os.fsync(store_fd)
                            if not _link_points_to(out.name, target, dir_fd=parent_fd):
                                fail(f"output entry changed during {operation}. Moved entry kept at {displaced}")
                            exchange(displaced, out, source_fd=store_fd, destination_fd=parent_fd)
                        except OSError as error:
                            raise OSError(
                                f"complete build activated at {out}. Changed entry kept at {displaced}. "
                                f"Restoring the entry failed: {error}"
                            ) from error
                        os.fsync(parent_fd)
                        os.fsync(store_fd)
                        _require_directory_identity(out.parent, parent_fd)
                        _require_directory_identity(store, store_fd)
                        fail(f"output entry changed during {operation}. Previous destination restored")
                    if legacy is None:
                        try:
                            os.unlink(switch.name, dir_fd=store_fd)
                        except OSError as error:
                            raise OSError(
                                f"complete build activated at {out}, but the previous link "
                                f"could not be retired at {switch}: {error}"
                            ) from error
                activated = True
            finally:
                if (not activated and _matches_directory_identity(out.parent, parent_fd)
                        and _matches_directory_identity(store, store_fd) and _matches_owned_link(switch, target)):
                    if generation.is_dir() and not _generation_is_public(out, target, generation, active_entry):
                        shutil.rmtree(generation)
                    switch.unlink()
        _finish_publication(out, store, target, generation_info, locks, parent_fd=parent_fd, store_fd=store_fd,
                            allowed=allowed, expected_manifest_sha256=draft_manifest)
