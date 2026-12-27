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

import contextlib

ROOTS = ("SOUL.md", "MEMORY.md", "memory", "skills", "config")
CREDENTIAL_NAME = (
    r"(?:password|passwd|secret|token|credential|"
    r"(?:api|access|signing|private|hmac|auth|encryption|master)[_-]?key)")
CREDENTIAL_KEY = re.compile(CREDENTIAL_NAME + r"(?:s[\w-]*|[_-]?(?:by|for|map)[\w-]*)?$", re.I)
REPO_KEYS = ("repo", "repository", "github_repo", "github-repo")
COMMIT_KEY = re.compile(r"(?:(?:git|commit)[_-]?)?(?:ref|revision|commit|sha(?:1|256)?)$", re.I)
SECRET = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|(?:sk-|gh[opusr]_|xox[baprs]-)[\w-]{8,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}|Bearer\s+[\w.+/=-]{8,}"
    r"|[\w.-]*" + CREDENTIAL_NAME +
    r"""["']?\s*[:=]\s*(?:["'][^"'\r\n]{3,}["']|[\w+/@=-]{8,}(?=\s|$|[,;]))""", re.I)
ASSIGNMENT = re.compile(r"""([\w.-]+)["']?\s*[:=]\s*["']?([A-Za-z0-9+/=_-]{24,}(?:\.[A-Za-z0-9_.-]+)?)""")


def public_assignment(key, value):
    if re.fullmatch("[a-f0-9]{64}", value):
        return True
    if COMMIT_KEY.fullmatch(key) and re.fullmatch("[a-f0-9]{40}", value):
        return True
    if key in ("hostMcpWorkspaceKey", "folder"):
        return bool(re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", value))
    if key.casefold() not in REPO_KEYS:
        return False
    if not re.fullmatch(r"[A-Za-z0-9](?:-?[A-Za-z0-9]){0,38}/[A-Za-z0-9_.-]{1,100}", value):
        return False
    # An unseparated mixed-case pair can also be a Base64 credential.
    if value.endswith(("/.", "/..")):
        return False
    if any(char in value for char in "-_.") or value.islower() or value.isupper():
        return True
    # Recognize ordinary capitalized words, without arbitrary case alternation.
    return all(re.fullmatch(r"[a-z]*(?:[A-Z][a-z]{2,})*", part) for part in value.split("/"))


def credential_block(text):
    """Recognize indented credential mappings without treating YAML as JSON."""
    level = None
    for line in text.lstrip("\ufeff").splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)
        if level is not None and indent > level:
            return True
        level = None
        header = re.fullmatch(r"""(?:-\s+)?["']?([\w.-]+)["']?\s*:\s*(?:#.*)?""", stripped)
        if header and CREDENTIAL_KEY.search(header[1]):
            level = indent
    return False


def sensitive(text):
    if SECRET.search(text) or ("\n" in text or "\r" in text) and credential_block(text):
        return True
    for match in ASSIGNMENT.finditer(text):
        key, value = match.groups()
        if CREDENTIAL_KEY.search(key):
            return True
        if match.end() == len(text) or text[match.end()] in "\t\n\r ,;\"'[]{}()":
            if public_assignment(key, value):
                continue
        if key.casefold() in REPO_KEYS and len(set(value)) >= 15:
            return True
        if (not value.startswith("/") and len(set(value)) >= 15
                and (any(ch.isdigit() for ch in value) or not value.isupper())):
            return True
    return False


TOKEN_COUNT = re.compile(
    r"(?:max(?:input|output|completion|context)?|prompt|completion|input|output|total|"
    r"context|budget|thinking|cached|reasoning)tokens")


def token_metadata(name, value):
    if name == "tokens" and isinstance(value, tuple):
        return all(key in ("input", "output", "total", "cached", "reasoning")
                   and type(count) is int and count >= 0 for key, count in value)
    if not TOKEN_COUNT.fullmatch(name):
        return False
    if isinstance(value, tuple):
        return any(key == "type" and kind in ("integer", "number") for key, kind in value)
    return type(value) is int and value >= 0


def scan_json(text):
    # Tuples preserve every decoded object pair, including overwritten values.
    # JSON arrays remain lists and inherit their enclosing credential scope.
    try:
        value = json.loads(text.lstrip("\ufeff"), object_pairs_hook=tuple)
    except json.JSONDecodeError:
        return
    pending = [(value, False)]
    while pending:
        item, scope = pending.pop()
        if isinstance(item, tuple):
            for key, child in item:
                if sensitive(key) or isinstance(child, str) and sensitive(key + "=" + child):
                    raise ValueError("SECRET_DETECTED")
                name = key.casefold().replace("_", "").replace("-", "")
                # Count metadata still receives ordinary content checks and
                # cannot cancel an enclosing credential field.
                child_scope = scope
                if CREDENTIAL_KEY.search(key) and not token_metadata(name, child):
                    child_scope = True
                pending.append((child, child_scope))
        elif isinstance(item, list):
            pending.extend((child, scope) for child in item)
        elif item is not None and type(item) is not bool and item != "":
            if scope or isinstance(item, str) and sensitive(item):
                raise ValueError("SECRET_DETECTED")


def scan_bytes(rel_path, data, allowlist=()):
    if sensitive(rel_path):
        raise ValueError("SECRET_DETECTED")
    try:
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = data.decode("utf-16")
        else:
            if b"\x00" in data:
                raise UnicodeError()
            text = data.decode("utf-8")
    except UnicodeError:
        if {"relPath": rel_path, "sha256": hashlib.sha256(data).hexdigest()} not in allowlist:
            raise ValueError("BINARY_FILE_BLOCKED") from None
        return
    scan_json(text)
    if sensitive(text):
        raise ValueError("SECRET_DETECTED")


def active_profile():
    override = os.getenv("ORCA_USER_DATA_PATH")
    if override:
        folder = Path(override)
    elif os.name == "nt":
        folder = Path(os.environ["APPDATA"]) / "orca"
    elif sys.platform == "darwin":
        folder = Path.home() / "Library/Application Support/orca"
    else:
        folder = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config") / "orca"
    path = canonical_no_link_path(folder / "orca-profile-index.json")
    try:
        ensure_single_hardlink(path)
    except FileNotFoundError:
        return "local-default"
    index = _parse_json(path.read_text(encoding="utf-8"))
    profile = index.get("activeProfileId") if isinstance(index, dict) else None
    if (not isinstance(profile, str) or not profile.strip()
            or len(validate_portable_relpath(profile).parts) != 1):
        raise ValueError("AMBIGUOUS_PROFILE")
    return profile


def identity(folder):
    path = folder / "bot.json"
    ensure_single_hardlink(path)
    return _parse_json(path.read_text(encoding="utf-8"))


def locate(bot_id, name):
    root = canonical_no_link_path(Path.home() / ".orca/bots")
    matches = []
    profile = active_profile()
    for folder in root.iterdir():
        if is_link_or_reparse(folder) or not folder.is_dir():
            continue
        try:
            record = identity(folder)
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("profileId", "local-default") != profile:
            continue
        if record.get("id") == bot_id or record.get("name") == name:
            matches.append((folder, record))
    if len(matches) != 1 or matches[0][1].get("id") != bot_id or matches[0][1].get("name") != name:
        raise ValueError("BOT_IDENTITY_MISMATCH")
    return matches[0][0]


def walk(path):
    info = os.lstat(path)
    if detect_cloud_placeholder(info):
        raise ValueError("CLOUD_PLACEHOLDER_NOT_LOCAL")
    validate_no_link_ancestors(path)
    if stat.S_ISDIR(info.st_mode):
        for child in sorted(path.iterdir()):
            yield from walk(child)
    else:
        yield path, ensure_single_hardlink(path)


def freeze(bot_id, name, allowlist, write, schedules=None):
    folder = locate(bot_id, name)
    lock = acquire_bot_lock(folder) if write else contextlib.nullcontext()
    manifest = {}
    files = {}
    with lock:
        if locate(bot_id, name) != folder:
            raise ValueError("BOT_IDENTITY_CHANGED")
        for row in schedules or ():
            if isinstance(row.get("prompt"), str):
                row["prompt"] = row["prompt"].replace(str(folder), "{{BOT_HOME}}").replace(
                    str(Path.home()), "{{HOME}}")
        scan_bytes("automations.json", json.dumps(schedules, ensure_ascii=False).encode())
        for root in ROOTS:
            path = folder / root
            try:
                os.lstat(path)
            except FileNotFoundError:
                continue
            for item, info in walk(path):
                rel = item.relative_to(folder).as_posix()
                data = item.read_bytes()
                scan_bytes(rel, data, allowlist)
                files[rel] = data
                manifest[rel] = dict(rel_path=rel, size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                                     mode=info.st_mode & 0o777)
        if "SOUL.md" not in manifest:
            raise ValueError("MISSING_SOUL")
    return manifest, files


def dispatch(request):
    # The shared terminal server paginates each response with P <index> and Q.
    # Its interpreter persists across calls, while each call has a fresh module.
    if request["op"] == "manifest":
        sys._obb_frozen = {}
        try:
            manifest, sys._obb_frozen = freeze(**request["options"])
            print(json.dumps(dict(files=manifest, schedules=request["options"].get("schedules", []))))
        except BotPendingIntentError:
            print(json.dumps(dict(error="BOT_PENDING_INTENT_PRESENT")))
        except (ValueError, OSError) as error:
            code = str(error)
            print(json.dumps(dict(error=code if re.fullmatch("[A-Z_]+", code) else "PROBE_FAILED")))
    elif request["op"] == "read":
        offset = request["offset"]
        data = sys._obb_frozen[request["path"]]
        sys.stdout.buffer.write(data[offset:offset + 16 * 1024 * 1024])
    else:
        raise ValueError("INVALID_REQUEST")


if __name__ == "__main__":
    dispatch(_parse_json(sys.stdin.read()))
