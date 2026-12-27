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

import base64
import errno
from pathlib import PurePosixPath, PureWindowsPath
import shutil
import subprocess
import zlib

sys.dont_write_bytecode = True
PACKAGE = "orca-bot-governance"
IDENT = r"[a-zA-Z0-9][a-zA-Z0-9_.-]*"
VERSION = re.compile(r"\bv?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\b")
ANCHOR = re.compile(rb"<!-- ([A-Za-z0-9_.-]+):(START|END)(?: (template|profile)=([A-Za-z0-9_.-]+))? -->")
MARK = re.compile(rb"<!--\s*[\w.-]+\s*:\s*(?:START|END)", re.I)
TERMINAL = ("committed", "rolled_back")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(IDENT, value), "Invalid identifier")
    validate_portable_relpath(value)
    return value


def read_bytes(path):
    ensure_single_hardlink(path)
    return path.read_bytes()


def read_json(path):
    return read_strict_json(path, require_single_link=True)


def digest(obj):
    return sha256_bytes(json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                   allow_nan=False, separators=(",", ":")).encode())


def semver(version):
    main, _, suffix = version.partition("-")
    parts = tuple((0, int(v)) if v.isdigit() else (1, v) for v in suffix.split("."))
    return tuple(map(int, main.split("."))), not suffix, parts


def check_versions(minimums):
    versions = {}
    for name, minimum in minimums.items():
        exe = shutil.which(identifier(name))
        require(exe and VERSION.fullmatch(minimum), "CLI unavailable: " + name)
        proc = subprocess.run([exe, "--version"], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=10, check=True)
        match = VERSION.search(proc.stdout + "\n" + proc.stderr)
        require(match and semver(match[1]) >= semver(VERSION.fullmatch(minimum)[1]),
                "CLI version below minimum: " + name)
        versions[name] = match[1]
    return versions


def sections(names):
    require(isinstance(names, list) and len(names) >= 2 and names.count("OVERLAY") == 1
            and len(set(names)) == len(names), "Invalid sections")
    return [identifier(name) for name in names]


def newline(data):
    data.decode("utf-8")
    rest = data.replace(b"\r\n", b"")
    require(not data.startswith(b"\xef\xbb\xbf") and b"\r" not in rest
            and not (b"\r\n" in data and b"\n" in rest), "BOM or mixed line endings")
    return b"\r\n" if b"\r\n" in data else b"\n"


def parse_soul(data, expected=None):
    data.decode("utf-8")
    result = {}
    offset = 0
    active = None
    for line in data.splitlines(keepends=True):
        body = line.rstrip(b"\r\n")
        if MARK.search(body):
            match = ANCHOR.fullmatch(body)
            require(match, "Malformed anchor")
            name, side, key, value = (v.decode() if v else None for v in match.groups())
            if side == "START":
                require(not active and name not in result, "Duplicate or nested section")
                require(not key or key == ("template" if name == "OVERLAY" else "profile"),
                        "Invalid section metadata")
                active = name
                result[name] = dict(start=offset, header_end=offset + len(body),
                                    value=identifier(value) if value else None)
            else:
                require(active == name and not key, "Unpaired section")
                result[name]["end"] = offset + len(body)
                active = None
        offset += len(line)
    require(not active and (expected is None or list(result) == sections(expected)), "Section order")
    sections(list(result))
    return result


def protected_bytes(data, parsed, changed):
    cursor = 0
    spans = []
    for name, info in parsed.items():
        if name in changed:
            spans.append(data[cursor:info["start"]])
            cursor = info["end"]
    return spans + [data[cursor:]]


def render_soul(current, request):
    action = request["action"]
    template = request["template"]
    name = identifier(template["id"])
    expected = sections(template["sections"])
    raw = template["text"].encode()
    src = parse_soul(raw, expected)
    require(src["OVERLAY"]["value"] == name, "Source template mismatch")
    if action == "validate":
        newline(raw)
        return raw
    if action in ("adopt", "tag"):
        require(request["single"] is True and request["selector"] != "all", "Single target required")
    present = current or b""
    if action == "check":
        ending = b"\r\n" if b"\r\n" in present else b"\n"
    else:
        ending = newline(present) if current is not None else newline(raw)
    newline(raw)
    raw = raw.replace(b"\r\n", b"\n").replace(b"\n", ending)
    src = parse_soul(raw, expected)
    if action == "adopt":
        require(expected[0] == "OVERLAY", "OVERLAY must precede managed sections")
        if MARK.search(present):
            old = parse_soul(present)
            require(old["OVERLAY"]["value"] and request.get("allow_overwrite_managed"),
                    "Already managed or bare")
        return raw
    parsed = parse_soul(present, expected)
    overlay = parsed["OVERLAY"]
    if action == "tag":
        require(bool(overlay["value"]) == bool(request.get("retag")), "Incorrect tag mode")
        left, right = overlay["start"], overlay["header_end"]
        line = f"<!-- OVERLAY:START template={name} -->".encode()
        result = present[:left] + line + present[right:]
        tagged = parse_soul(result, expected)["OVERLAY"]
        require(result[:tagged["start"]] == present[:left] and
                result[tagged["header_end"]:] == present[right:], "Tag changed other bytes")
        return result
    require(overlay["value"] == name, "Template mismatch")
    choice = request.get("sections", "all")
    selected = set(expected) - {"OVERLAY"} if choice == "all" else set(choice.split(","))
    require(selected and "OVERLAY" not in selected and selected <= set(expected), "Invalid selection")
    if not request.get("include_custom"):
        selected = {n for n in selected if parsed[n]["value"] != "custom"}
    result = present
    for section in reversed(expected):
        if section not in selected:
            continue
        target, source = parsed[section], src[section]
        require(action == "check" or target["start"] > overlay["end"], "Managed prefix protected")
        chunk = raw[source["start"]:source["end"]]
        result = result[:target["start"]] + chunk + result[target["end"]:]
    updated = parse_soul(result, expected)
    require(protected_bytes(result, updated, selected) == protected_bytes(present, parsed, selected),
            "Protected bytes changed")
    return result


def portable(name):
    require("\\" not in name, "Backslash in package path")
    for part in validate_portable_relpath(name).parts:
        require(part.casefold() not in (".git", "state", "__pycache__", ".ds_store")
                and not part.casefold().endswith(".pyc"), "Forbidden package path: " + name)
    return unicodedata.normalize("NFC", name).casefold()


def unique_paths(paths):
    seen = {}
    for name in paths:
        portable(name)
        for parent in (Path(name), *Path(name).parents):
            if parent == Path("."):
                continue
            key = portable(parent.as_posix())
            require(seen.setdefault(key, parent.as_posix()) == parent.as_posix(), "Package path collision")


def package_info(files, executable=(), modes=None):
    unique_paths(files)
    require(files.get("SKILL.md", b"").decode().strip(), "Missing or empty SKILL.md")
    hashes = {key: sha256_bytes(value) for key, value in files.items()}
    require(set(executable) <= files.keys(), "Missing executable")
    return dict(content_sha256=digest(hashes), files=hashes, exec_files=sorted(set(executable)),
                modes=modes if modes is not None else "not_applicable_windows")


def scan_tree(root):
    root = canonical_no_link_path(root)
    files, modes, names = {}, {}, []
    def visit(folder):
        for item in folder.iterdir():
            name = item.relative_to(root).as_posix()
            portable(name)
            names.append(name)
            require(not is_link_or_reparse(item), "Link in package")
            if item.is_dir():
                visit(item)
            else:
                files[name] = read_bytes(item)
                modes[name] = stat.S_IMODE(item.stat().st_mode)
    visit(root)
    unique_paths(names)
    return files, modes


def package_at(root):
    files, modes = scan_tree(root)
    return package_info(files, [name for name, mode in modes.items() if mode & 0o111]
                        if os.name != "nt" else [], modes if os.name != "nt" else None)


def desired(info):
    result = dict(info)
    if os.name == "nt":
        result.update(exec_files=[], modes="not_applicable_windows")
    else:
        result["modes"] = {name: 0o755 if name in info["exec_files"] else 0o644
                           for name in info["files"]}
    return result


def snapshot(path, kind):
    validate_no_link_ancestors(path)
    if not path.exists():
        return None
    if kind == "private_skill":
        return package_at(path)
    return sha256_bytes(read_bytes(path))


def check_references(bot, soul, changes):
    """Validate the complete effective pair, including references outside managed sections."""
    text = (soul or b"").decode().replace("\\", "/")
    cache = dict(changes)
    aliases = {key.casefold(): key for key in changes}
    pattern = r"(?<![\w.-])skills/([a-zA-Z0-9_.-]+)(?:/([^\s\x22\x27<>\x60|)\]}]+))?"
    lists = [m.span(1) for m in re.finditer(
        r"""(?im)\bexec_files\b["']?\s*[:=]\s*(\[[^\]]*\]|(?:[ \t]*-[ \t]+[^\n]+\n?)+|[^\n]*)""", text)]
    for match in re.finditer(pattern, text):
        key = identifier(match[1].rstrip(".,;"))
        require(aliases.get(key.casefold(), key) == key, "R04 ambiguous package spelling")
        if key not in cache:
            cache[key] = snapshot(bot / "skills" / key, "private_skill")
        info = cache[key]
        require(info, "R04 missing skill: " + key)
        raw = (match[2] or "").rstrip(".,;:!?，。")
        rel = raw.rstrip("/")
        prefix = text[text.rfind("\n", 0, match.start()) + 1:match.start()]
        executable = (any(start <= match.start() < end for start, end in lists)
                      or re.search(r"""(?:exec|run)\s*[:=]?\s*["']?\s*$""", prefix)
                      or re.search(r"(?:^|\x60|[$] )\./$", prefix))
        if rel:
            portable(rel)
            if raw.endswith("/") and not executable:
                require(any(p.startswith(raw) for p in info["files"]), "R04 missing directory: " + rel)
            else:
                require(rel in info["files"], "R04 missing file: " + rel)
        if executable:
            require(rel and not raw.endswith("/"), "R04 expected executable file")
            if os.name != "nt":
                require(rel in info["exec_files"], "R04 missing executable: " + rel)


def exchange(left, right):
    libc = ctypes.CDLL(None, use_errno=True)
    path = ctypes.c_char_p
    integer = ctypes.c_int
    try:
        if sys.platform == "darwin":
            fn = libc.renamex_np
            fn.argtypes = [path, path, ctypes.c_uint]
            args = (os.fsencode(left), os.fsencode(right), 2)
        elif sys.platform.startswith("linux"):
            fn = libc.renameat2
            fn.argtypes = [integer, path, integer, path, ctypes.c_uint]
            args = (-100, os.fsencode(left), -100, os.fsencode(right), 2)
        else:
            return False
    except AttributeError:
        return False
    fn.restype = integer
    if fn(*args) == 0:
        return True
    number = ctypes.get_errno()
    if number in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP):
        return False
    raise OSError(number, os.strerror(number))


def backup_root():
    path = canonical_no_link_path(default_lock_root().parents[1] / PACKAGE / "backups")
    for reserved in (Path.home() / ".orca/bots", Path.home() / ".agents/skills"):
        require(not paths_overlap(path, reserved), "Reserved backup location")
    return path


def tx_root(tx_id):
    require(re.fullmatch("[0-9a-f]{32}", tx_id), "Expected full transaction ID")
    return canonical_no_link_path(backup_root() / tx_id)


def bot_home(bot_id):
    root = canonical_no_link_path(Path.home() / ".orca/bots")
    identifier(bot_id)
    matches = []
    candidates = root.iterdir() if root.is_dir() else ()
    for path in candidates:
        try:
            if is_link_or_reparse(path) or not path.is_dir():
                continue
            if read_json(path / "bot.json")["id"] == bot_id:
                matches.append(path)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    require(len(matches) == 1, "Bot missing or ambiguous: " + bot_id)
    return validate_no_link_ancestors(matches[0])


def location(req):
    kind = req["kind"]
    if kind == "controller_config":
        config = canonical_no_link_path(req["config_dir"])
        require(config.is_absolute() and not paths_overlap(config, backup_root()), "Invalid config")
        return config, config / "config.json"
    bot = bot_home(req["bot_id"])
    if kind == "soul":
        return bot, bot / "SOUL.md"
    require(kind == "private_skill", "Invalid transaction kind")
    name = identifier(req["skill"])
    portable(name)
    live = canonical_no_link_path(bot / "skills" / name)
    if live.parent.exists():
        for sibling in live.parent.iterdir():
            require(sibling.name == name or sibling.name.casefold() != name.casefold(),
                    "Ambiguous package spelling")
    require(not paths_overlap(live, Path.home() / ".agents/skills"), "Global skill overlap")
    return bot, live


def lock_resource(target):
    root, _ = location(target)
    if target["kind"] == "controller_config":
        bots = Path.home() / ".orca/bots"
        for parent in (root, *root.parents):
            if lexical_path_key(parent.parent) == lexical_path_key(bots):
                identifier(read_json(parent / "bot.json")["id"])
                return parent
    return root


def global_image(name):
    return snapshot(Path.home() / ".agents/skills" / name, "private_skill")


def optional_bytes(path):
    try:
        return read_bytes(path)
    except FileNotFoundError:
        return None


def guard_self(req, own_id):
    if own_id and req["bot_id"] == own_id and req["action"] != "check":
        require(req["kind"] != "soul", "SELF_SOUL_FORBIDDEN")
        if req.get("skill", "").casefold() == PACKAGE:
            require(req["action"] == "sync" and req.get("target_self"), "SELF_SKILL_FORBIDDEN")


def evaluate(req, own_id, simulated=None):
    bot, live = location(req)
    kind = req["kind"]
    guard_self(req, own_id)
    before = snapshot(live, kind)
    result = dict(before=before, existed_before=before is not None, live_path=str(live))
    data = None
    changes = dict(simulated or {})
    if kind == "controller_config":
        require(req["action"] == "apply", "Invalid configuration action")
        data = req["text"].encode()
        result["overrides"] = snapshot(bot / "overrides.json", kind)
        result["after"] = sha256_bytes(data)
    else:
        soul = optional_bytes(bot / "SOUL.md")
        result["soul_sha256"] = sha256_bytes(soul) if soul is not None else None
        if kind == "soul":
            require(req["action"] in ("adopt", "tag", "sync", "check"), "Invalid SOUL action")
            result["versions"] = check_versions(req["minimums"])
            data = soul = render_soul(soul, req)
            result["after"] = sha256_bytes(data)
        else:
            name = req["skill"]
            require(req["action"] in ("uninstall", "sync", "check"), "Invalid skill action")
            uninstall = req["action"] == "uninstall"
            after = None if uninstall else desired(req["package"])
            if after:
                unique_paths(after["files"])
                require("SKILL.md" in after["files"] and after["content_sha256"] == digest(after["files"])
                        and set(after["exec_files"]) <= after["files"].keys(), "Invalid package manifest")
            if req.get("target_self"):
                required = {"scripts/gov.py", "scripts/_target_ops.py", "scripts/_replace_self.py",
                            "scripts/_obg/_config_state.py", "scripts/_obg/_sources.py",
                            "scripts/_shared/_fleet_common.py", "scripts/_shared/_orca_remote.py",
                            "assets/config.example.json"}
                require(before and required <= after["files"].keys(), "Incomplete self package")
            changes[name] = after
            other = global_image(name)
            require(not (other and req.get("forbid_global")), "Global collision")
            result.update(after=after, global_before=other, global_shadow_warning=other is not None,
                          global_untouched=True)
        if not (req["action"] == "uninstall" and req.get("allow_referenced")):
            check_references(bot, soul, changes)
    result["changed"] = before != result["after"]
    return result, data


def backup_path(m):
    return tx_root(m["tx_id"]) / digest(m["bot_id"]) / "before"


def backup_matches(m):
    recorded = m["before"]
    if m["kind"] == "private_skill" and recorded and os.name != "nt":
        recorded = dict(recorded, exec_files=[], modes={p: 0o600 for p in recorded["files"]})
    return snapshot(backup_path(m), m["kind"]) == recorded


def manifest_path(m):
    return tx_root(m["tx_id"]) / "manifest.json"


def ledger_path(m):
    return canonical_no_link_path(Path(m["state_dir"]) / "tx" / (m["tx_id"] + ".json"))


def validate_manifest(m):
    require(type(m["schemaVersion"]) is int and m["schemaVersion"] == 1
            and m["kind"] in ("soul", "private_skill", "controller_config")
            and m["decision"] in (*TERMINAL, "prepared")
            and m["existed_before"] is (m["before"] is not None), "Invalid TxManifest")
    identifier(m["bot_id"])
    require(re.fullmatch("[0-9a-f]{32}", m["tx_id"])
            and re.fullmatch("[0-9a-f]{64}", m["plan_sha256"])
            and isinstance(m["env_id"], str) and m["env_id"] and type(m["target_self"]) is bool
            and m["platform"] in ("windows", "win32", "darwin", "linux")
            and m["changed"] is True and m["before"] != m["after"]
            and type(m["created_at"]) in (int, float), "Invalid transaction metadata")
    # Transport paths belong to the target. Keep their original spelling in the digest.
    path_type = PureWindowsPath if m["platform"] in ("windows", "win32") else PurePosixPath
    fields = ["state_dir", "bot_dir", "live_path"]
    if m["kind"] == "private_skill":
        fields.extend(("old_path", "new_path"))
        identifier(m["skill"])
        require(m["direction"] in ("forward", "reverse") and m["global_untouched"] is True
                and "global_before" in m, "Incomplete skill manifest")
    else:
        require(not m["target_self"] and m["after"] is not None, "Invalid file transaction")
    if m["kind"] == "controller_config":
        fields.append("config_dir")
        require(m["env_id"] == "local" and "overrides" in m, "Invalid configuration manifest")
    else:
        require(isinstance(m["bot_identity"], list) and len(m["bot_identity"]) == 2
                and all(type(number) is int for number in m["bot_identity"])
                and "soul_sha256" in m, "Missing Bot identity")
    for field in fields:
        raw = m[field]
        require(isinstance(raw, str) and "\x00" not in raw, "Invalid transaction path")
        path = path_type(raw)
        require(path.is_absolute() and ".." not in path.parts, "Invalid transaction path: " + field)
    for image in (m["before"], m["after"]):
        if image is not None:
            if m["kind"] == "private_skill":
                require(image["content_sha256"] == digest(image["files"]), "Invalid tree digest")
                unique_paths(image["files"])
                values = image["files"].values()
            else:
                values = [image]
            require(all(re.fullmatch("[0-9a-f]{64}", v) for v in values), "Invalid image")
    require(m["integrity"] == digest({k: v for k, v in m.items() if k != "integrity"}),
            "Damaged TxManifest")
    return m


def save_manifest(m, decision):
    m["decision"] = decision
    m.pop("integrity", None)
    m["integrity"] = digest(m)
    validate_manifest(m)
    path = manifest_path(m)
    ledger = ledger_path(m)
    ensure_private_dir(ledger.parent)
    for dest in (path, ledger):
        atomic_write_json(dest, m)
        require(read_json(dest) == m, "Ledger readback failed")


def history(tx_id):
    path = tx_root(tx_id) / "manifest.json"
    verify_private_owner_acl(path.parent)
    m = validate_manifest(read_json(path))
    require(m["tx_id"] == tx_id and backup_matches(m), "Transaction or backup mismatch")
    return m


def load_manifest(tx_id):
    m = history(tx_id)
    bot, live = location(m)
    if "bot_identity" in m:
        identity = bot.stat()
        require(m["bot_identity"] == [identity.st_dev, identity.st_ino], "Replaced target directory")
    require(m["tx_id"] == tx_id and str(bot) == m["bot_dir"] and str(live) == m["live_path"],
            "Transaction target changed")
    if m["kind"] == "private_skill":
        stage = canonical_no_link_path(bot / ".tmp-obg-stage" / tx_id)
        require(m["old_path"] == str(stage / ".old") and m["new_path"] == str(stage / "new"),
                "Stage mismatch")
    return m


def write_tree(path, info, files):
    path.mkdir(mode=0o700)
    for name, checksum in info["files"].items():
        portable(name)
        data = files[name]
        require(sha256_bytes(data) == checksum, "Payload mismatch")
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = 0o600 if os.name == "nt" else info["modes"][name]
        atomic_write_bytes(target, data, mode=mode)
    require(package_at(path) == info, "Tree readback failed")


def prepare(req, image, state, payload):
    bot, live = location(req)
    root = tx_root(req["tx_id"])
    ensure_private_dir(root.parent)
    root.mkdir(mode=0o700)
    verify_private_owner_acl(root)
    m = dict(image, schemaVersion=1, state_dir=str(state), bot_dir=str(bot),
             created_at=time.time(), target_self=req.get("target_self", False))
    for field in ("tx_id", "kind", "bot_id", "skill", "config_dir", "env_id", "platform",
                  "allow_two_step_swap", "allow_referenced", "plan_sha256"):
        if field in req:
            m[field] = req[field]
    if m["kind"] == "controller_config":
        ensure_private_dir(bot)
    identity = bot.stat()
    m["bot_identity"] = [identity.st_dev, identity.st_ino]
    require(not ledger_path(m).exists(), "Existing ledger")
    backup = backup_path(m)
    ensure_private_dir(backup.parent)
    if m["kind"] == "private_skill":
        if live in Path.cwd().parents or Path.cwd() == live:
            os.chdir(bot)
        if live.parent.exists():
            verify_private_owner_acl(live.parent)
        else:
            ensure_private_dir(live.parent)
        parent = ensure_private_dir(bot / ".tmp-obg-stage")
        stage = parent / m["tx_id"]
        stage.mkdir(mode=0o700)
        require(stage.stat().st_dev == live.parent.stat().st_dev, "Cross-volume stage")
        m.update(direction="forward", old_path=str(stage / ".old"), new_path=str(stage / "new"))
        files = {}
        if m["before"]:
            files = scan_tree(live)[0]
            protected = m["before"]
            if os.name != "nt":
                protected = dict(protected, exec_files=[], modes={p: 0o600 for p in files})
            write_tree(backup, protected, files)
        if m["after"]:
            files.update({p: base64.b64decode(b, validate=True) for p, b in payload.items()})
            write_tree(stage / "new", m["after"], files)
        if m["target_self"]:
            require(m["before"] and m["skill"] == PACKAGE, "Invalid self target")
            helper = read_bytes(live / "scripts/_replace_self.py")
            require(sha256_bytes(helper) == m["before"]["files"]["scripts/_replace_self.py"],
                    "Helper changed")
            atomic_write_bytes(root / "replace.py", helper)
            require(read_bytes(root / "replace.py") == helper, "Helper copy mismatch")
    elif m["existed_before"]:
        atomic_write_bytes(backup, read_bytes(live))
    require(backup_matches(m), "Backup failed")
    save_manifest(m, "prepared")
    return m


def move(source, target):
    for attempt in range(6):
        require(not os.path.lexists(target), "Occupied destination")
        try:
            source.rename(target)
            return
        except OSError as exc:
            if attempt == 5 or not is_transient_lock_error(exc):
                raise
            time.sleep(0.05 * 2 ** attempt)


def swap(m, reverse=False):
    live = Path(m["live_path"])
    new, old = Path(m["new_path"]), Path(m["old_path"])
    before, after = m["before"], m["after"]
    if reverse:
        before, after = after, before
        ensure_private_dir(new.parent.parent)
        new.parent.mkdir(mode=0o700)
        if after:
            write_tree(new, after, scan_tree(backup_path(m))[0])
    require(new.parent.stat().st_dev == live.parent.stat().st_dev, "Cross-volume stage")
    require(snapshot(live, m["kind"]) == before and snapshot(new, m["kind"]) == after,
            "THIRD_VALUE")
    if not before:
        move(new, live)
    elif not after:
        move(live, old)
    elif os.name == "nt" or not exchange(live, new):
        require(os.name == "nt" or m.get("allow_two_step_swap"), "ATOMIC_SWAP_UNSUPPORTED")
        move(live, old)
        try:
            move(new, live)
        except BaseException:
            if not os.path.lexists(live) and package_at(old) == before:
                move(old, live)
            raise
    if before:
        require(package_at(old if old.exists() else new) == before, "Displaced package mismatch")


def clear_stage(m):
    stage = Path(m["new_path"]).parent
    if validate_no_link_ancestors(stage).exists():
        for path in stage.iterdir():
            require(path.name in ("new", ".old") and package_at(path) in (m["before"], m["after"]),
                    "Unknown staged data")
        shutil.rmtree(stage)


def verify_result(m, wanted, allow_broken=False):
    bot, live = location(m)
    require(snapshot(live, m["kind"]) == wanted, "THIRD_VALUE")
    if m["kind"] == "private_skill":
        require(global_image(m["skill"]) == m["global_before"], "Global skill changed")
    if m["kind"] != "controller_config" and not allow_broken:
        check_references(bot, optional_bytes(bot / "SOUL.md"), {})


def commit(req, image, data, state, payload, lock):
    bot, live = location(req)
    if not image["changed"]:
        return dict(decision="no_change")
    m = prepare(req, image, state, payload)
    if m["target_self"]:
        return m
    require(snapshot(live, m["kind"]) == m["before"], "THIRD_VALUE")
    if m["kind"] != "controller_config":
        require(snapshot(bot / "SOUL.md", "soul") == m["soul_sha256"], "SOUL drift")
    if m["kind"] == "private_skill":
        begin_swap(lock, m)
        try:
            swap(m)
        except Exception:
            if snapshot(live, m["kind"]) == m["before"]:
                save_manifest(m, "rolled_back")
                clear_stage(m)
                clear_pending_intent(lock)
            raise
    else:
        if m["kind"] == "controller_config":
            require(snapshot(bot / "overrides.json", m["kind"]) == m["overrides"], "Override drift")
        atomic_write_bytes(live, data)
    verify_result(m, m["after"], m.get("allow_referenced", False))
    save_manifest(m, "committed")
    if m["kind"] == "private_skill":
        clear_stage(m)
        clear_pending_intent(lock)
    return m


def self_phase(path, phase, decision=None):
    m = load_manifest(path.parent.name)
    require(manifest_path(m) == path and m["target_self"] and m["decision"] == "prepared"
            and read_json(ledger_path(m)) == m, "Invalid self transaction")
    lock = KernelFileLock("bot", m["bot_dir"])
    pending = read_json(lock.path.with_suffix(".pending.json"))
    for key in ("tx_id", "live_path", "old_path"):
        require(pending[key] == m[key], "Wrong pending intent")
    require(pending["manifest_path"] == str(path), "Wrong intent path")
    try:
        with lock:
            raise ValueError("Expected active parent lock")
    except OSError as exc:
        require(exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK), "Unknown lock error")
    if phase == "rollback_check" and not os.path.lexists(m["live_path"]):
        slots = swap_state(m, None)
        require(slots["displaced"] == m["before"] and slots["staged"] == m["after"], "THIRD_VALUE")
        require(global_image(PACKAGE) == m["global_before"], "Global drift")
        soul = optional_bytes(Path(m["bot_dir"]) / "SOUL.md")
        require(snapshot(Path(m["bot_dir"]) / "SOUL.md", "soul") == m["soul_sha256"], "SOUL drift")
        check_references(Path(m["bot_dir"]), soul, {PACKAGE: m["before"]})
        return
    original = phase in ("pre", "rollback_verify")
    other = Path(m["new_path"] if original else m["old_path"])
    require(package_at(other) == m["after" if original else "before"], "THIRD_VALUE")
    require(not os.path.lexists(m["old_path" if original else "new_path"]), "Unexpected tree")
    require(snapshot(Path(m["bot_dir"]) / "SOUL.md", "soul") == m["soul_sha256"], "SOUL drift")
    verify_result(m, m["before" if original else "after"])
    check_references(Path(m["bot_dir"]), optional_bytes(Path(m["bot_dir"]) / "SOUL.md"),
                     {PACKAGE: m["after" if original else "before"]})
    if decision:
        save_manifest(m, decision)
        if decision == "committed":
            clear_stage(m)


def begin_swap(lock, m):
    write_pending_intent(lock, tx_id=m["tx_id"], manifest_path=manifest_path(m),
                         live_path=m["live_path"], old_path=m["old_path"])


def matching_pending(lock, m):
    path = _pending_path(lock)
    if not path.exists():
        return False
    intent = read_json(path)
    require(all(intent[k] == m[k] for k in ("tx_id", "live_path", "old_path"))
            and intent["manifest_path"] == str(manifest_path(m)), "Unrelated pending intent")
    return True


def swap_state(m, current):
    new, old = Path(m["new_path"]), Path(m["old_path"])
    if new.parent.exists():
        require(set(new.parent.iterdir()) <= {new, old}, "Unknown stage entries")
    staged = snapshot(new, m["kind"])
    displaced = snapshot(old, m["kind"])
    start, end = m["before"], m["after"]
    if m["direction"] == "reverse":
        start, end = end, start
    triple = current, displaced, staged
    require(m["direction"] in ("forward", "reverse"), "Invalid swap direction")
    valid = [(start, None, end), (None, start, end), (end, start, None),
             (end, None, start), (end, None, None)]
    if m["direction"] == "reverse" or m["decision"] in TERMINAL:
        valid.append((start, None, None))
    require(triple in valid, "THIRD_VALUE: unrecognized swap state")
    return dict(direction=m["direction"], staged=staged, displaced=displaced)


def paired_ledger(m):
    path = ledger_path(m)
    require(path.exists(), "Missing transaction ledger, preserve backup for inspection")
    other = validate_manifest(read_json(path))
    mutable = {"decision", "integrity"}
    ordinary_swap = m["kind"] == "private_skill" and not m["target_self"]
    if ordinary_swap:
        mutable.add("direction")
    require({k: v for k, v in other.items() if k not in mutable}
            == {k: v for k, v in m.items() if k not in mutable}, "Unrelated ledger")
    # save_manifest writes the backup copy first. Only accept splits in that order.
    if other["decision"] != m["decision"] and not ordinary_swap:
        require((m["decision"], other["decision"]) in (
            ("committed", "prepared"), ("rolled_back", "prepared"), ("rolled_back", "committed")),
            "Inconsistent transaction decisions")
    return other


def rescue(req, own_id, apply, lock):
    action = req["action"]
    cleanup = action == "cleanup-backups"
    m = history(req["tx_id"]) if cleanup else load_manifest(req["tx_id"])
    bot, live = Path(m["bot_dir"]), Path(m["live_path"])
    pending = matching_pending(lock, m)
    skill = m["kind"] == "private_skill"
    require(all(req[k] == m[k] for k in ("env_id", "platform", "kind", "bot_id")),
            "Wrong transaction target")
    other = paired_ledger(m) if cleanup or not skill or m["target_self"] else None
    recovering = m["decision"] == "prepared" or pending or (other is not None and other != m)
    if recovering:
        require(action == "rollback", "Unsettled transaction")
    current = None if cleanup else snapshot(live, m["kind"])
    image = dict(integrity=m["integrity"], live=current, decision=m["decision"])
    if cleanup:
        image["offline"] = not bot.exists()
        if not image["offline"] and m["kind"] != "controller_config":
            identity = bot.stat()
            image["offline"] = (m.get("bot_identity") != [identity.st_dev, identity.st_ino]
                                or not (bot / "bot.json").exists()
                                or read_json(bot / "bot.json")["id"] != m["bot_id"])
    if recovering:
        if skill:
            image.update(swap=swap_state(m, current), pending=pending)
            if m["target_self"]:
                require(m["decision"] in ("prepared", "rolled_back") and m["before"]
                        and current == m["before"] and m["skill"] == PACKAGE
                        and m["direction"] == "forward" and not os.path.lexists(m["old_path"]),
                        "Self recovery requires restored original live tree")
                require(snapshot(bot / "SOUL.md", "soul") == m["soul_sha256"], "SOUL drift")
            elif ledger_path(m).exists():
                other = paired_ledger(m)
        else:
            require(not pending and current in (m["before"], m["after"]), "THIRD_VALUE")
            if m["decision"] == "rolled_back":
                require(current == m["before"], "THIRD_VALUE")
        if other is not None:
            image["ledger"] = other["integrity"]
    if action == "rollback":
        if not (recovering and m["target_self"]):
            guard_self(dict(m, action=action), own_id)
        require(recovering or (m["decision"] == "committed" and current == m["after"]), "THIRD_VALUE")
        if m["kind"] == "soul":
            check_references(bot, optional_bytes(backup_path(m)), {})
        elif m["kind"] == "private_skill":
            check_references(bot, optional_bytes(bot / "SOUL.md"), {m["skill"]: m["before"]})
            require(global_image(m["skill"]) == m["global_before"], "Global drift")
    else:
        require(action == "cleanup-backups", "Unknown rescue operation")
        root = tx_root(m["tx_id"])
        require({p.name for p in root.iterdir()} == {"manifest.json", backup_path(m).parent.name}
                and set(backup_path(m).parent.iterdir()) == ({backup_path(m)} if m["existed_before"] else set()),
                "Unexpected backup contents")
    if not apply:
        return image
    require(digest(image) == digest(req["expected"]), "Rescue plan drift")
    if action == "cleanup-backups":
        if skill and not image["offline"] and "bot_identity" in m:
            require(load_manifest(m["tx_id"]) == m, "Target changed")
            clear_stage(m)
        ledger = ledger_path(m)
        require(ledger.exists() and read_json(ledger) == m, "Ledger drift")
        # A read-only parent can still contain a writable package tree. Check
        # removal permissions before rmtree can destroy part of the first backup.
        if os.name != "nt":
            for directory in (root.parent, root, backup_path(m).parent, ledger.parent):
                if not os.access(directory, os.W_OK | os.X_OK):
                    raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(directory))
        shutil.rmtree(root)
        require(not os.path.lexists(root), "Incomplete backup cleanup")
        if m["env_id"] != "local":
            receipts = ensure_private_dir(backup_root().parent / "cleanup-receipts")
            atomic_write_json(receipts / (m["tx_id"] + ".json"),
                              dict(integrity=m["integrity"], plan_sha256=req["plan_sha256"]))
        ledger.unlink()
        return dict(decision="cleaned", tx_id=m["tx_id"])
    if m["kind"] == "private_skill":
        if live in Path.cwd().parents or Path.cwd() == live:
            os.chdir(bot)
        if not pending:
            begin_swap(lock, m)
        if recovering and current is None and m["before"] and m["after"]:
            # The first rename completed. Restore X directly from its verified slot.
            slot = "old_path" if m["direction"] == "forward" else "new_path"
            move(Path(m[slot]), live)
        elif current != m["before"]:
            if recovering:
                clear_stage(m)
            m["direction"] = "reverse"
            save_manifest(m, "prepared")
            swap(m, reverse=True)
    elif current != m["before"]:
        original = read_bytes(backup_path(m)) if m["existed_before"] else None
        require(original is None or sha256_bytes(original) == m["before"], "Damaged backup")
        require(snapshot(live, m["kind"]) == m["after"], "THIRD_VALUE")
        if original is None:
            live.unlink()
        else:
            atomic_write_bytes(live, original)
    verify_result(m, m["before"])
    save_manifest(m, "rolled_back")
    if m["kind"] == "private_skill":
        clear_stage(m)
        clear_pending_intent(lock)
    return m


def dispatch(message):
    op = message["op"]
    if op in ("batch_check", "batch_cleanup"):
        items = message["items"]
        if any(i["request"]["action"] in ("adopt", "tag") for i in items):
            require(len(items) == 1, "Single target required")
        return [dispatch(dict(item, op="preview")) for item in items]
    if op == "inventory":
        result = {}
        for key in message["bots"]:
            bot = bot_home(key)
            with acquire_bot_lock(bot):
                directory = validate_no_link_ancestors(bot / "skills")
                result[key] = sorted(p.name for p in directory.iterdir()
                                     if not is_link_or_reparse(p) and p.is_dir()) if directory.exists() else []
        return result
    if op == "verify_absent":
        target = message["target"]
        require(target["kind"] in ("soul", "private_skill"), "Invalid remote target")
        bot, live = location(target)
        with acquire_bot_lock(bot):
            require(not tx_root(target["tx_id"]).exists(), "Transaction appeared")
            return dict(live_path=str(live), current=snapshot(live, target["kind"]))
    if op == "tx_status":
        tx = message["tx_id"]
        if not tx_root(tx).exists():
            receipt = backup_root().parent / "cleanup-receipts" / (tx + ".json")
            return dict(missing=True, tx_id=tx, cleanup=read_json(receipt) if receipt.exists() else None)
        m = history(tx)
        with acquire_bot_lock(m["bot_dir"], allow_pending_intent=True) as lock:
            m = history(tx)
            pending = matching_pending(lock, m)
            current = snapshot(Path(m["live_path"]), m["kind"])
            result = dict(manifest=m, current=current, pending=pending)
            if m["kind"] == "private_skill":
                if pending or m["decision"] == "prepared":
                    result["swap"] = swap_state(load_manifest(tx), current)
            else:
                result["ledger_mismatch"] = paired_ledger(m) != m
                if result["ledger_mismatch"] or m["decision"] == "prepared":
                    load_manifest(tx)
                    require(current in (m["before"], m["after"]), "THIRD_VALUE")
            return result
    require(op in ("preview", "apply"), "Invalid operation")
    apply = op == "apply"
    req = message["request"]
    own_id = message.get("self_bot_id")
    recovery = req["action"] in ("rollback", "cleanup-backups")
    target = history(req["tx_id"]) if recovery else req
    if recovery and target["kind"] != "controller_config":
        resource = target["bot_dir"]
    else:
        resource = lock_resource(target)
    with acquire_bot_lock(resource, allow_pending_intent=recovery) as lock:
        if recovery:
            return rescue(req, own_id, apply, lock)
        if req.get("target_self"):
            require(own_id == req["bot_id"] and req["skill"] == PACKAGE
                    and req["action"] == "sync", "Invalid self request")
        if apply:
            require(re.fullmatch("[a-f0-9]{64}", req["plan_sha256"]), "Plan digest required")
        image, data = evaluate(req, own_id, None if apply else message.get("simulated"))
        if not apply:
            return image
        require(req["action"] in ("sync", "adopt", "tag", "uninstall", "apply")
                and digest(image) == digest(req["expected"]), "Plan drift")
        state = message.get("state_dir") or backup_root().parent
        return commit(req, image, data, state, message.get("payload", {}), lock)


if __name__ == "__main__":
    message = loads_strict_json(sys.stdin.read())
    if "compressed" in message:
        packed = base64.b64decode(message["compressed"], validate=True)
        require(len(packed) <= 512 * 1024, "PTY payload too large")
        message = loads_strict_json(zlib.decompress(packed).decode())
    print(json.dumps(dispatch(message), allow_nan=False))
