# <<<ORCA_FLEET_MANAGED:FLEET_FS_FULL_START>>>
# <<<ORCA_FLEET_MANAGED:FLEET_FS_FRONT_START>>>
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import threading
import time
import unicodedata


def detect_cloud_placeholder(st):
    tag = getattr(st, "st_reparse_tag", 0)
    return (tag & 0xFFFF0FFF) == 0x9000001A or tag == 0x80000021


def is_link_or_reparse(path):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    return (stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)
            or getattr(st, "st_reparse_tag", 0) != 0)


def validate_no_link_ancestors(path, stop_at=None):
    path = Path(path).expanduser()
    if ".." in path.parts:
        raise ValueError("Parent traversal")
    path = path.absolute()
    if stop_at is not None:
        path.relative_to(Path(stop_at).absolute())
    for part in (*reversed(path.parents), path):
        if is_link_or_reparse(part):
            raise ValueError(f"Link or reparse point: {part}")
    return path


def _windows_long_path(path):
    # Expand DOS aliases only in the existing prefix. Never resolve a junction
    # to decide what the expected spelling should be.
    prefix = path
    while True:
        try:
            before = os.lstat(prefix)
            break
        except FileNotFoundError:
            if prefix == prefix.parent:
                raise
            prefix = prefix.parent
    expand = ctypes.windll.kernel32.GetLongPathNameW
    expand.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
    expand.restype = ctypes.c_uint32
    size = expand(str(prefix), None, 0)
    if not size:
        raise ctypes.WinError()
    buffer = ctypes.create_unicode_buffer(size)
    if not 0 < expand(str(prefix), buffer, size) < size:
        raise OSError("Cannot expand Windows path")
    if not os.path.samestat(before, os.lstat(prefix)):
        raise ValueError("Path replaced during expansion")
    long_prefix = Path(buffer.value)
    return long_prefix / path.relative_to(prefix), prefix, long_prefix, before


def canonical_no_link_path(path):
    path = validate_no_link_ancestors(path)
    expected = path
    if os.name == "nt":
        expected, prefix, long_prefix, original = _windows_long_path(path)
    resolved = path.resolve()
    if resolved != expected:
        raise ValueError("Path changed during validation")
    if os.name == "nt":
        validate_no_link_ancestors(resolved)
        validate_no_link_ancestors(path)
        if _windows_long_path(path)[0] != resolved or resolved.resolve() != resolved:
            raise ValueError("Path changed during expansion")
        # A missing suffix can appear during validation. Compare the original
        # prefix under both spellings even if the second expansion went deeper.
        for spelling in (prefix, long_prefix):
            if not os.path.samestat(original, os.lstat(spelling)):
                raise ValueError("Path replaced during validation")
    return resolved


def canonical_lock_key_path(path):
    return lexical_path_key(canonical_no_link_path(path))


def lexical_path_key(path):
    """Compare spelling without resolving links or accessing virtual members."""
    value = str(path)
    if sys.platform == "darwin":
        return unicodedata.normalize("NFD", value).casefold()
    return value.casefold() if os.name == "nt" else value


def validate_portable_relpath(relpath):
    parts = re.split(r"[\\/]", os.fspath(relpath))
    for part in parts:
        stem = part.split(".")[0].rstrip()
        if (not part or part.endswith((" ", ".")) or re.search(r'[\x00-\x1f\x7f:<>|"?*]', part)
                or re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³]", stem, re.I)):
            raise ValueError(f"Invalid path component: {part!r}")
    return Path(*parts)


def paths_overlap(a, b):
    first, second = map(canonical_lock_key_path, (a, b))
    try:
        return os.path.commonpath([first, second]) in (first, second)
    except ValueError:  # different drives
        return False


def ensure_single_hardlink(path):
    st = os.lstat(validate_no_link_ancestors(path))
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError("Expected a single-link regular file")
    return st


def _windows_security_api():
    from ctypes import c_int, c_uint32, c_void_p, c_wchar_p
    api, kernel = ctypes.windll.advapi32, ctypes.windll.kernel32
    pointer, word = c_void_p, c_uint32
    signatures = (
        (kernel.GetCurrentProcess, pointer, []),
        (kernel.CloseHandle, c_int, [pointer]),
        (kernel.LocalFree, pointer, [pointer]),
        (kernel.CreateFileW, pointer, [c_wchar_p, word, word, pointer, word, word, pointer]),
        (kernel.GetFileInformationByHandle, c_int, [pointer, pointer]),
        (api.OpenProcessToken, c_int, [pointer, word, pointer]),
        (api.GetTokenInformation, c_int, [pointer, word, pointer, word, pointer]),
        (api.GetNamedSecurityInfoW, word, [c_wchar_p, word, word, pointer, pointer,
                                           pointer, pointer, pointer]),
        (api.SetNamedSecurityInfoW, word, [c_wchar_p, word, word, pointer, pointer,
                                           pointer, pointer]),
        (api.GetSecurityDescriptorControl, c_int, [pointer, pointer, pointer]),
        (api.EqualSid, c_int, [pointer, pointer]),
        (api.IsWellKnownSid, c_int, [pointer, word]),
        (api.GetAce, c_int, [pointer, word, pointer]),
        (api.InitializeAcl, c_int, [pointer, word, word]),
        (api.CreateWellKnownSid, c_int, [word, pointer, pointer, pointer]),
        (api.AddAccessAllowedAceEx, c_int, [pointer, word, word, word, pointer]),
    )
    for function, result, arguments in signatures:
        function.restype = result
        function.argtypes = arguments
    return api, kernel


def _set_private_dacl(api, path, user, default_owner, directory):
    # ACL header plus at most four ACEs with SECURITY_MAX_SID_SIZE (68) bytes.
    acl = ctypes.create_string_buffer(8 + 4 * (8 + 68))
    if not api.InitializeAcl(acl, len(acl), 2):
        raise ctypes.WinError()
    principals = [user]
    if not api.EqualSid(user, default_owner):
        principals.append(default_owner)
    for kind in (22, 26):  # LocalSystem, BUILTIN Administrators
        sid = ctypes.create_string_buffer(68)
        size = ctypes.c_uint32(len(sid))
        if not api.CreateWellKnownSid(kind, None, sid, ctypes.byref(size)):
            raise ctypes.WinError()
        if not any(api.EqualSid(sid, other) for other in principals):
            principals.append(sid)
    for sid in principals:
        # OBJECT_INHERIT | CONTAINER_INHERIT for private directories, FILE_ALL_ACCESS.
        if not api.AddAccessAllowedAceEx(acl, 2, 3 if directory else 0, 0x1F01FF, sid):
            raise ctypes.WinError()
    validate_no_link_ancestors(path)
    # DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
    # Inheritable ACEs may propagate to existing children, even with a
    # protected parent. Never rewrite a populated directory by name.
    if directory and next(path.iterdir(), None) is not None:
        raise PermissionError(f"Cannot safely propagate permissions below {path}")
    error = api.SetNamedSecurityInfoW(str(path), 1, 0x80000004, None, None, acl, None)
    if error:
        raise ctypes.WinError(error)


def _windows_acl(path, *, repair=False, created=False, fd=None, require_protected=False):
    from ctypes import byref, c_void_p, c_uint32
    api, kernel = _windows_security_api()
    owner, acl, descriptor, token = (c_void_p() for _ in range(4))
    pins = []
    try:
        if repair:
            # Deny rename/delete sharing while inspecting and updating by name.
            # OPEN_REPARSE_POINT ensures even a raced junction is inspected itself.
            for part in (*reversed(path.parents), path):
                handle = kernel.CreateFileW(str(part), 0, 3, None, 3, 0x02200000, None)
                if handle == c_void_p(-1).value:
                    raise ctypes.WinError()
                pins.append(handle)
                info = (c_uint32 * 13)()
                if not kernel.GetFileInformationByHandle(handle, info):
                    raise ctypes.WinError()
                if info[0] & 0x400:
                    raise PermissionError(part)
            if fd is None:
                if not info[0] & 0x10:
                    raise NotADirectoryError(path)
            elif info[10] != 1 or _identity(fd) != (info[7], info[11], info[12]):
                raise PermissionError("Lock replaced or aliased")
        if (api.GetNamedSecurityInfoW(str(path), 1, 5, byref(owner), None, byref(acl),
                                     None, byref(descriptor)) or not owner.value or not acl.value):
            raise PermissionError(path)
        if not api.OpenProcessToken(kernel.GetCurrentProcess(), 8, byref(token)):
            raise ctypes.WinError()

        def token_sid(kind):
            size = c_uint32()
            api.GetTokenInformation(token, kind, None, 0, byref(size))
            buffer = ctypes.create_string_buffer(size.value)
            if not api.GetTokenInformation(token, kind, buffer, len(buffer), byref(size)):
                raise ctypes.WinError()
            # from_buffer retains the backing TOKEN_USER or TOKEN_OWNER storage.
            return c_void_p.from_buffer(buffer)

        user, default_owner = token_sid(1), token_sid(4)
        if not (api.EqualSid(owner, user) or api.EqualSid(owner, default_owner)):
            raise PermissionError(path)
        tighten = created
        if repair or require_protected:
            control, revision = ctypes.c_ushort(), c_uint32()
            if not api.GetSecurityDescriptorControl(descriptor, byref(control), byref(revision)):
                raise ctypes.WinError()
            if not control.value & 0x1000:  # SE_DACL_PROTECTED
                if require_protected:
                    raise PermissionError(f"Unprotected DACL: {path}")
                tighten = True
        for index in range(ctypes.c_ushort.from_address(acl.value + 4).value):
            ace = c_void_p()
            if not api.GetAce(acl, index, byref(ace)):
                raise ctypes.WinError()
            kind, flags = (ctypes.c_ubyte * 2).from_address(ace.value)
            if kind == 1:  # ACCESS_DENIED_ACE
                continue
            if kind != 0:
                raise PermissionError(path)
            sid = c_void_p(ace.value + 8)
            # OWNER RIGHTS represents the already verified object owner.
            if (api.IsWellKnownSid(sid, 71) or api.EqualSid(user, sid) or api.EqualSid(default_owner, sid)
                    or api.IsWellKnownSid(sid, 22) or api.IsWellKnownSid(sid, 26)):
                continue
            if not repair or not flags & 0x10:  # Never rewrite an explicit foreign grant.
                raise PermissionError(path)
            tighten = True
        if repair and tighten:
            _set_private_dacl(api, path, user, default_owner, fd is None)
    finally:
        if token.value:
            kernel.CloseHandle(token)
        if descriptor.value:
            kernel.LocalFree(descriptor)
        for handle in reversed(pins):
            kernel.CloseHandle(handle)


def verify_private_owner_acl(path, *, require_protected=False):
    path = validate_no_link_ancestors(path)
    st = os.lstat(path)
    if os.name == "nt":
        _windows_acl(path, require_protected=require_protected)
    elif st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise PermissionError(path)


def ensure_private_dir(path):
    path = canonical_no_link_path(path)
    missing = []
    for step in (path, *path.parents):
        try:
            os.lstat(step)
            break
        except FileNotFoundError:
            missing.append(step)

    # Protect each new parent while empty, before creating its first child.
    # An existing target still needs verification and possible repair.
    for step in reversed(missing or [path]):
        try:
            step.mkdir(mode=0o700)
            created = True
        except FileExistsError:
            if not step.is_dir():
                raise
            created = False
        if os.name == "nt":
            _windows_acl(validate_no_link_ancestors(step), repair=True, created=created)
        verify_private_owner_acl(step, require_protected=True)
        if os.name != "nt" and stat.S_IMODE(os.lstat(step).st_mode) != 0o700:
            os.chmod(step, 0o700)
    return path


def default_lock_root():
    base = (os.environ["LOCALAPPDATA"] if os.name == "nt" else
            os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not Path(base).is_absolute():
        raise ValueError("Absolute state home required")
    return Path(base) / "orca-fleet-skills" / "locks"


LOCK_RANK = {"run": 0, "bot": 1, "root": 2}
# Embedded copies share a single registry, even when imported under different names.
_guard, _held = vars(sys).setdefault("_orca_fleet_locks", (threading.Lock(), {}))


class LockOrderError(RuntimeError):
    pass


def _identity(fd):
    st = os.fstat(fd)
    if os.name != "nt":
        return st.st_dev, st.st_ino
    import msvcrt
    info = (ctypes.c_uint32 * 13)()
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
    _, kernel = _windows_security_api()
    if kernel.GetFileInformationByHandle(handle, info):
        if info[11] or info[12]:
            return info[7], info[11], info[12]
    if not st.st_ino:
        raise OSError("Unverifiable lock identity")
    return st.st_dev, st.st_ino


class KernelFileLock:
    def __init__(self, kind, resource, *, lock_root=None, blocking=False):
        self.rank = LOCK_RANK[kind]
        key = hashlib.sha256(canonical_lock_key_path(resource).encode()).hexdigest()[:16]
        self.path = canonical_no_link_path(lock_root or default_lock_root()) / f"{kind}_{key}.lock"
        self.blocking = blocking
        self.fd = None

    def acquire(self):
        with _guard:
            if any(pid == os.getpid() and rank >= self.rank for pid, rank in _held.values()):
                raise LockOrderError("Required order: run < bot < root")
            _held[self] = os.getpid(), self.rank
        try:
            ensure_private_dir(self.path.parent)
            validate_no_link_ancestors(self.path)
            try:
                ensure_single_hardlink(self.path)
            except FileNotFoundError:
                pass
            if os.name == "nt":
                try:
                    self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                    created = True
                except FileExistsError:
                    self.fd = os.open(self.path, os.O_RDWR)
                    created = False
                ensure_single_hardlink(self.path)
                _windows_acl(self.path, repair=True, created=created, fd=self.fd)
            else:
                self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            verify_private_owner_acl(self.path, require_protected=True)
            if os.name != "nt" and os.fstat(self.fd).st_mode & 0o077:
                raise PermissionError("Lock file must be private")
            if os.name == "nt":
                import msvcrt
                os.lseek(self.fd, 0, 0)
                try:
                    msvcrt.locking(self.fd, msvcrt.LK_LOCK if self.blocking else msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    if not self.blocking and exc.errno in (
                        errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLOCK", 36)
                    ):
                        raise BlockingIOError(exc.errno, "Lock is busy") from exc
                    raise
            else:
                import fcntl
                flags = fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB)
                fcntl.flock(self.fd, flags)
            ensure_single_hardlink(self.path)
            with self.path.open("rb") as check:
                if _identity(self.fd) != _identity(check.fileno()):
                    raise OSError("Lock replaced")
            if os.fstat(self.fd).st_size == 0:
                os.write(self.fd, b"\0")
            if os.fstat(self.fd).st_size != 1:
                raise OSError("Invalid lock length")
            return self
        except BaseException:
            self._close()
            raise

    def _close(self):
        try:
            if self.fd is not None:
                os.close(self.fd)
        finally:
            self.fd = None
            with _guard:
                _held.pop(self, None)

    def release(self):
        if self.fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(self.fd, 0, 0)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            self._close()

    def __enter__(self):
        return self.acquire() if self.fd is None else self

    def __exit__(self, *exc):
        self.release()


def _pending_path(lock):
    if _held.get(lock) != (os.getpid(), LOCK_RANK["bot"]) or lock.fd is None:
        raise LockOrderError("Bot lock required")
    return validate_no_link_ancestors(lock.path.with_suffix(".pending.json"))


def _reject(value):
    raise ValueError(f"Invalid JSON value or duplicate key: {value!r}")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _reject(key)
        result[key] = value
    return result


def _parse_json(text):
    def finite(value):
        number = float(value)
        if abs(number) == float("inf"):
            _reject(value)
        return number
    return json.loads(text, object_pairs_hook=_unique, parse_constant=_reject, parse_float=finite)


class BotPendingIntentError(RuntimeError):
    code = "BOT_PENDING_INTENT_PRESENT"

    def __init__(self, path, record):
        self.pending_path = path
        self.manifest_path = record.get("manifest_path")
        super().__init__(f"{self.code}: inspect {self.manifest_path or path}. Only if verified "
                         f"and live is absent, rename {record.get('old_path')} to "
                         f"{record.get('live_path')}. Verify recovery before deleting {path}.")


def acquire_bot_lock(bot_dir, *, lock_root=None, allow_pending_intent=False):
    lock = KernelFileLock("bot", bot_dir, lock_root=lock_root).acquire()
    try:
        path = _pending_path(lock)
        if path.exists():
            ensure_single_hardlink(path)
            if allow_pending_intent is not True:
                try:
                    record = _parse_json(path.read_text(encoding="utf-8"))
                except ValueError:
                    record = {}
                raise BotPendingIntentError(path, record if isinstance(record, dict) else {})
        return lock
    except BaseException:
        lock.release()
        raise


def write_pending_intent(lock, *, tx_id, manifest_path, live_path, old_path, created_at=None):
    path = _pending_path(lock)
    record = dict(tx_id=tx_id, manifest_path=str(manifest_path), live_path=str(live_path),
                  old_path=str(old_path), created_at=created_at or time.time())
    data = json.dumps(record, allow_nan=False).encode()
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return path


def clear_pending_intent(lock):
    path = _pending_path(lock)
    ensure_single_hardlink(path)
    path.unlink()
# <<<ORCA_FLEET_MANAGED:FLEET_FS_FRONT_END>>>


def loads_strict_json(text):
    return _parse_json(text)


def read_strict_json(path, *, require_single_link=False):
    path = validate_no_link_ancestors(path)
    if require_single_link:
        ensure_single_hardlink(path)
    elif not stat.S_ISREG(os.lstat(path).st_mode):
        raise ValueError("Expected a regular JSON file")
    return loads_strict_json(path.read_text(encoding="utf-8"))


def is_transient_lock_error(exc):
    return getattr(exc, "winerror", None) in (5, 32, 33)


def atomic_write_bytes(target, data, *, mode=0o600, staging_dir=None, retries=5):
    target = canonical_no_link_path(target)
    staging = canonical_no_link_path(staging_dir or target.parent)
    if retries < 0 or os.stat(staging).st_dev != os.stat(target.parent).st_dev:
        raise ValueError("Invalid retry count or cross-volume staging")
    fd, name = tempfile.mkstemp(dir=staging)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            os.chmod(name, mode)
        for attempt in range(retries + 1):
            validate_no_link_ancestors(target)
            if target.exists():
                ensure_single_hardlink(target)
            try:
                os.replace(name, target)
                name = None
                break
            except OSError as exc:
                if attempt == retries or not is_transient_lock_error(exc):
                    raise
                time.sleep(min(0.05 * 2 ** attempt, 1))
        if os.name != "nt":
            try:
                directory = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                pass
    finally:
        if name is not None:
            Path(name).unlink(missing_ok=True)


def atomic_write_json(target, obj, **kwargs):
    data = json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    atomic_write_bytes(target, data.encode(), **kwargs)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with validate_no_link_ancestors(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
# <<<ORCA_FLEET_MANAGED:FLEET_FS_FULL_END>>>
# <<<ORCA_FLEET_MANAGED:ORCA_CLI_MIN_START>>>
import json
import os
import shutil
import subprocess
import sys

INHERITED_ROUTING_ENV_VARS = ("ORCA_ENVIRONMENT", "ORCA_PAIRING_CODE", "ORCA_REMOTE_PAIRING")

def sanitized_orca_env(env=None):
    source = os.environ if env is None else env
    return {k: v for k, v in source.items() if k.upper() not in INHERITED_ROUTING_ENV_VARS}

def resolve_orca_bin(env=None):
    env = os.environ if env is None else env
    name = "orca"
    if "ORCA_CLI_COMMAND" in env:
        name = env["ORCA_CLI_COMMAND"]
    elif env.get("ORCA_DEV_REPO_ROOT"):
        name = "orca-dev"
    elif sys.platform.startswith("linux") and not env.get("ORCA_TERMINAL_HANDLE"):
        name = "orca-ide"
    executable = shutil.which(name, path=env.get("PATH"))
    if not executable or (sys.platform.startswith("linux") and os.path.realpath(executable) == "/usr/bin/orca"):
        raise FileNotFoundError(f"Orca CLI unavailable: {name}")
    return executable

def run_orca_cli_minimal(args, *, timeout=30.0, env=None):
    clean = sanitized_orca_env(env)
    proc = subprocess.run([resolve_orca_bin(clean), *args], env=clean, timeout=timeout,
                          capture_output=True, encoding="utf-8", stdin=subprocess.DEVNULL)
    data = json.loads(proc.stdout)
    if proc.returncode or data.get("ok") is not True:
        raise RuntimeError(f"Orca request failed: {args[0]}")
    return data["result"]
# <<<ORCA_FLEET_MANAGED:ORCA_CLI_MIN_END>>>

import argparse
import contextlib
import gzip
import tarfile
import uuid

DEFAULT_ADMITTED_ROOTS = ("SOUL.md", "MEMORY.md", "memory", "skills", "config")
MANAGED_FILES = ("AGENTS.md", "CLAUDE.md", "bot.json")
CLAIMED_ROOT_ASSETS = ("status.json", "latest", "snapshots", "tools", "README.md")
STAGING_REL = "tools/.obb-staging"
CONFLICT_SUFFIXES = (".!sync", ".conflict", ".sync-conflict-", "conflicted copy")


def require(condition, code):
    if not condition:
        raise ValueError(code)


def scan_root_conflicts(backup_root, suffixes=CONFLICT_SUFFIXES):
    stems = tuple(Path(name).stem.casefold() for name in CLAIMED_ROOT_ASSETS)
    conflicts = []
    with os.scandir(canonical_no_link_path(backup_root)) as entries:
        for entry in entries:
            name = entry.name.casefold()
            if any(name.startswith(stem) and name[len(stem):].startswith((".", " ", "-", "_", "("))
                   for stem in stems) and any(marker in name for marker in suffixes):
                conflicts.append(entry.name)
    return sorted(conflicts)


def check_root(root):
    require(not scan_root_conflicts(root), "ROOT_SYNC_CONFLICT")
    for name in CLAIMED_ROOT_ASSETS:
        path = validate_no_link_ancestors(root / name)
        if path.exists():
            if name in ("status.json", "README.md"):
                ensure_single_hardlink(path)
            else:
                require(path.is_dir(), "INVALID_ROOT_ASSET")
    tools = root / "tools"
    if tools.exists():
        for child in tools.iterdir():
            if child.name == ".obb-staging":
                continue
            require(child.name in ("restore_bot.py", "restore_bot.py.sha256"), "UNKNOWN_TOOL")
            ensure_single_hardlink(child)


def plan_restore_paths(files, target_dir=None):
    seen = {}
    paths = {}
    siblings = {}
    for rel in files:
        require(isinstance(rel, str) and "\\" not in rel, "INVALID_PATH")
        path = validate_portable_relpath(rel)
        parts = path.parts
        require(parts[0] in DEFAULT_ADMITTED_ROOTS and
                (len(parts) == 1) == (parts[0] in DEFAULT_ADMITTED_ROOTS[:2]), "FORBIDDEN_ROOT")
        final = Path(target_dir or "") / path
        require(len(str(final).encode("utf-16-le")) < 520, "PATH_TOO_LONG")
        for index, name in enumerate(parts, 1):
            require(len(name.encode()) <= 255, "COMPONENT_TOO_LONG")
            prefix = "/".join(parts[:index])
            key = unicodedata.normalize("NFC", prefix).casefold()
            item = prefix, index == len(parts)
            require(key not in seen or (not item[1] and seen[key] == item), "PATH_COLLISION")
            seen[key] = item
            if target_dir:
                dest = validate_no_link_ancestors(Path(target_dir) / prefix)
                if dest.parent.is_dir() and dest.parent not in siblings:
                    spellings = {}
                    for child in dest.parent.iterdir():
                        normalized = unicodedata.normalize("NFC", child.name).casefold()
                        spellings.setdefault(normalized, set()).add(child.name)
                    siblings[dest.parent] = spellings
                normalized = unicodedata.normalize("NFC", dest.name).casefold()
                variants = siblings.get(dest.parent, {}).get(normalized, set())
                require(not variants or variants == {dest.name}, "TARGET_PATH_COLLISION")
                if dest.exists():
                    if item[1]:
                        ensure_single_hardlink(dest)
                    else:
                        require(dest.is_dir(), "PREFIX_CONFLICT")
        paths[rel] = final
    require("SOUL.md" in paths, "MISSING_SOUL")
    return paths


def validate_bundle(bundle):
    require(bundle["schemaVersion"] == 2 and type(bundle["schemaVersion"]) is int
            and isinstance(bundle["files"], dict) and isinstance(bundle["bot_id"], str)
            and bundle["bot_id"], "INVALID_BUNDLE")
    plan_restore_paths(bundle["files"])
    for name, meta in bundle["files"].items():
        require(meta["rel_path"] == name and type(meta["size"]) is int and meta["size"] >= 0
                and type(meta["mode"]) is int and 0 <= meta["mode"] <= 0o777
                and re.fullmatch("[0-9a-f]{64}", meta["sha256"]), "INVALID_MEMBER")


def verify_data(data, meta):
    require(len(data) == meta["size"] and sha256_bytes(data) == meta["sha256"], "MEMBER_MISMATCH")


def read_archive(path, *, retain=True):
    ensure_single_hardlink(path)
    files = {}
    seen = set()
    with gzip.open(path, "rb") as stream, tarfile.open(fileobj=stream, mode="r|") as archive:
        header = archive.next()
        require(header and header.name == "bundle.json" and header.isreg()
                and header.size <= 16 * 1024 * 1024, "INVALID_HEADER")
        bundle = loads_strict_json(archive.extractfile(header).read().decode())
        validate_bundle(bundle)
        while True:
            member = archive.next()
            if member is None:
                break
            name = member.name
            require(member.isreg() and not member.sparse and name not in seen
                    and name in bundle["files"], "UNEXPECTED_MEMBER")
            meta = bundle["files"][name]
            require(member.size == meta["size"] and member.mode == meta["mode"], "BAD_METADATA")
            seen.add(name)
            digest = hashlib.sha256()
            chunks = []
            with archive.extractfile(member) as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
                    if retain:
                        chunks.append(chunk)
            require(digest.hexdigest() == meta["sha256"], "MEMBER_MISMATCH")
            if retain:
                files[name] = b"".join(chunks)
        while stream.read(65536):
            pass
    require(seen == bundle["files"].keys(), "INCOMPLETE_ARCHIVE")
    return bundle, files


def tree_files(folder):
    validate_no_link_ancestors(folder)
    if not folder.exists():
        return
    for item in folder.iterdir():
        validate_no_link_ancestors(item)
        if item.is_dir():
            yield from tree_files(item)
        else:
            ensure_single_hardlink(item)
            yield item


def fingerprint(path):
    try:
        info = ensure_single_hardlink(path)
    except FileNotFoundError:
        return None
    return [sha256_file(path), stat.S_IMODE(info.st_mode) if os.name == "posix" else None]


def expected(meta):
    return [meta["sha256"], meta["mode"] if os.name == "posix" else None]


class MirrorConflict(ValueError):
    def __init__(self):
        super().__init__("MIRROR_SYNC_CONFLICT")


def conflict_path(relative):
    return any(marker in part.casefold() for part in relative.parts for marker in CONFLICT_SUFFIXES)


def check_mirror_conflicts(folder, files, *, remove_all=False):
    """Classify one enumeration. Only returned paths are eligible for cleanup."""
    validate_no_link_ancestors(folder)
    extras, empty_dirs = [], []
    if not folder.exists():
        return extras, empty_dirs
    directories = {parent.as_posix() for name in files for parent in Path(name).parents}
    pending = [folder]
    while pending:
        for item in pending.pop().iterdir():
            validate_no_link_ancestors(item)
            relative = item.relative_to(folder)
            name = relative.as_posix()
            if item.is_dir():
                if name not in directories:
                    if conflict_path(relative):
                        raise MirrorConflict()
                    empty_dirs.append(item)
                pending.append(item)
            else:
                ensure_single_hardlink(item)
                if conflict_path(relative) and (name not in files or fingerprint(item) != expected(files[name])):
                    raise MirrorConflict()
                if name not in files and (remove_all or name != "bundle.json"):
                    extras.append(item)
    return extras, list(reversed(empty_dirs))


def verify_latest_mirror(folder, bundle):
    validate_bundle(bundle)
    check_mirror_conflicts(folder, bundle["files"])
    actual = {p.relative_to(folder).as_posix() for p in tree_files(folder)}
    require(actual == set(bundle["files"]) | {"bundle.json"}, "MIRROR_SET_MISMATCH")
    current = read_strict_json(folder / "bundle.json", require_single_link=True)
    require(json.dumps(current, sort_keys=True) == json.dumps(bundle, sort_keys=True), "BAD_MIRROR")
    for name, meta in bundle["files"].items():
        require(fingerprint(folder / name) == expected(meta), "BAD_MIRROR_FILE")


def restore_source(source, root, retain):
    if root:
        check_root(root)
        tool = root / "tools/restore_bot.py"
        checksum = root / "tools/restore_bot.py.sha256"
        if tool.exists() or checksum.exists():
            require(checksum.read_text(encoding="utf-8").split() == [sha256_file(tool), "restore_bot.py"],
                    "INVALID_TOOL_CHECKSUM")
        status = read_strict_json(root / "status.json", require_single_link=True)
        require(status["schemaVersion"] == 2, "INVALID_STATUS")
        if source.parent.name == "latest":
            record = status["bots"][source.name]
            bundle = read_strict_json(source / "bundle.json", require_single_link=True)
            require(bundle == record["bundle"], "UNTRUSTED_MIRROR")
            verify_latest_mirror(source, record["bundle"])
            return bundle, {name: (source / name).read_bytes() for name in bundle["files"]} if retain else {}
        hashes = [snap["sha256"] for bot in status["bots"].values()
                  for snap in bot["snapshots"] if snap["name"] == source.name]
        ensure_single_hardlink(source)
        require(hashes == [sha256_file(source)], "UNTRUSTED_ARCHIVE")
    require(source.name.endswith(".tar.gz"), "EXPECTED_ARCHIVE")
    return read_archive(source, retain=retain)


def restore_files(target, paths, before, bundle, files):
    tx_id = uuid.uuid4().hex
    base = default_lock_root().parent / "restore"
    nearest = next(p for p in (base, *base.parents) if p.exists())
    if nearest.stat().st_dev != target.parent.stat().st_dev or paths_overlap(base, target):
        base = target.parent
    tx = canonical_no_link_path(base / (".orca-restore-tx-" + tx_id))
    tx.mkdir(mode=0o700, parents=True)
    ensure_private_dir(tx)
    changed = []
    created = []
    for name, dest in paths.items():
        verify_data(files[name], bundle["files"][name])
        if before[name]:
            copy = tx / name
            copy.parent.mkdir(parents=True, exist_ok=True)
            ensure_single_hardlink(dest)
            atomic_write_bytes(copy, dest.read_bytes(), mode=before[name][1] if os.name == "posix" else 0o600)
            require(sha256_file(copy) == before[name][0], "TARGET_CHANGED")
    atomic_write_json(tx / "manifest.json", dict(target=str(target), before=before, bundle=bundle))
    try:
        for name, dest in paths.items():
            meta = bundle["files"][name]
            require(fingerprint(dest) == before[name], "THIRD_VALUE")
            if before[name] == expected(meta):
                continue
            for folder in reversed(dest.parents):
                if not folder.exists():
                    validate_no_link_ancestors(folder).mkdir(mode=0o700)
                    created.append(folder)
            changed.append(name)
            atomic_write_bytes(dest, files[name], mode=meta["mode"])
        for name, dest in paths.items():
            require(fingerprint(dest) == expected(bundle["files"][name]), "THIRD_VALUE")
    except BaseException:
        conflicts = []
        for name in reversed(changed):
            dest = paths[name]
            current = fingerprint(dest)
            if current == before[name]:
                continue
            if current != expected(bundle["files"][name]):
                conflicts.append(name)
                continue
            if before[name]:
                copy = tx / name
                ensure_single_hardlink(copy)
                require(sha256_file(copy) == before[name][0], "BACKUP_CHANGED")
                atomic_write_bytes(dest, copy.read_bytes(), mode=before[name][1] if os.name == "posix" else 0o600)
            else:
                dest.unlink()
            require(fingerprint(dest) == before[name], "ROLLBACK_FAILED")
        for folder in reversed(created):
            with contextlib.suppress(OSError):
                folder.rmdir()
        require(not conflicts, "THIRD_VALUE")
        raise
    return str(tx)


def automation_plan(target, bundle):
    identity = read_strict_json(target / "bot.json", require_single_link=True)
    name = identity["name"]
    require(name and not name.startswith("-"), "INVALID_BOT_NAME")
    inventory = run_orca_cli_minimal(["automations", "list", "--environment", "local", "--json"])
    require(not inventory.get("truncated") and not inventory.get("orphanCount"), "INCOMPLETE_LIST")
    existing = {}
    for item in inventory["automations"]:
        row = run_orca_cli_minimal(["automations", "show", item["id"], "--environment",
                                    "local", "--json"])["automation"]
        require(row["id"] == item["id"], "AUTOMATION_CHANGED")
        if (row.get("bot") or {}).get("botId") == identity["id"]:
            require(row["name"] not in existing, "DUPLICATE_AUTOMATION")
            existing[row["name"]] = row
    actions = []
    review = []
    names = set()
    for row in bundle.get("automations", []):
        label = row["name"]
        require(label not in names, "DUPLICATE_AUTOMATION")
        names.add(label)
        if (row["needs_review"] or not all(row.get(k) for k in ("name", "prompt", "rrule", "timezone"))
                or row["runsIn"] != "new" or row["resultsTo"] != "chat"):
            review.append(label)
            continue
        prompt = row["prompt"].replace("{{BOT_HOME}}", str(target)).replace("{{HOME}}", str(Path.home()))
        fields = dict(name=label, prompt=prompt, rrule=row["rrule"], timezone=row["timezone"])
        if label in existing:
            require(all(existing[label].get(k) == v for k, v in fields.items()), "AUTOMATION_CONFLICT")
            continue
        require(all(isinstance(v, str) and not v.startswith("-") for v in fields.values()),
                "INVALID_AUTOMATION_FIELDS")
        actions.append(["automations", "create", "--disabled", "--bot", name, "--runs-in", "new",
                        "--results-to", "chat", "--name", label, "--prompt", prompt,
                        "--trigger", row["rrule"], "--timezone", row["timezone"],
                        "--environment", "local", "--json"])
    return dict(actions=actions, needs_review=review, bot_id=identity["id"])


def create_missing(plan):
    for argv in plan["actions"]:
        identifier = run_orca_cli_minimal(argv)["automation"]["id"]
        row = run_orca_cli_minimal(["automations", "show", identifier, "--environment", "local",
                                    "--json"])["automation"]
        require(row["id"] == identifier and row["enabled"] is False
                and row["bot"]["botId"] == plan["bot_id"]
                and all(row[key] == argv[argv.index(flag) + 1] for key, flag in
                        (("name", "--name"), ("prompt", "--prompt"), ("rrule", "--trigger"),
                         ("timezone", "--timezone"))), "AUTOMATION_UNVERIFIED")


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--source", "--archive", "--latest", required=True)
    parser.add_argument("--target", "--target-dir", required=True)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--automations-only", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    parser.add_argument("--expect-plan-sha")
    args = parser.parse_args()
    source = canonical_no_link_path(args.source)
    target = canonical_no_link_path(args.target)
    root = source.parent.parent if source.parent.name in ("latest", "snapshots") else None
    require(not paths_overlap(root or source, target) and target.parent.is_dir(), "INVALID_TARGET")
    with contextlib.ExitStack() as locks:
        if args.apply:
            locks.enter_context(acquire_bot_lock(target))
            if root:
                locks.enter_context(KernelFileLock("root", root))
        bundle, files = restore_source(source, root, args.apply)
        paths = plan_restore_paths(bundle["files"], target)
        before = {name: fingerprint(path) for name, path in paths.items()}
        managed = {name: fingerprint(target / name) for name in MANAGED_FILES}
        require(args.automations_only or args.force or not any(before.values()), "TARGET_CONFLICT_USE_FORCE")
        if managed["bot.json"] and not args.force:
            identity = read_strict_json(target / "bot.json", require_single_link=True)
            require(identity["id"] == bundle["bot_id"], "BOT_IDENTITY_MISMATCH")
        plan = dict(source=str(source), target=str(target), bundle=bundle, before=before,
                    managed=managed, force=args.force)
        if args.automations_only:
            plan["automation_plan"] = automation_plan(target, bundle)
        result = dict(restore_plan_sha=sha256_bytes(json.dumps(plan, sort_keys=True).encode()),
                      files=0 if args.automations_only else len(paths), applied=False)
        if args.automations_only:
            result.update(plan["automation_plan"])
        if args.apply:
            require(args.expect_plan_sha == result["restore_plan_sha"], "PLAN_CHANGED")
            if args.automations_only:
                create_missing(plan["automation_plan"])
            else:
                result["transaction"] = restore_files(target, paths, before, bundle, files)
            result["applied"] = True
        print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        message = str(error)
        if not re.fullmatch("[A-Z_]+", message) and not isinstance(error, BotPendingIntentError):
            message = "RESTORE_FAILED"
        print(json.dumps(dict(error=message)))
        sys.exit(2 if message == "PLAN_CHANGED" else 1)
