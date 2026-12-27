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
import subprocess

def is_transient_lock_error(exc):
    return getattr(exc, "winerror", None) in (5, 32, 33)

def retry(action, delays=(0.5, 1, 2, 4, 8)):
    for delay in (*delays, None):
        try:
            return action()
        except OSError as exc:
            if delay is None or not is_transient_lock_error(exc):
                raise
            time.sleep(delay)

def move(source, target):
    if os.path.lexists(target):
        raise ValueError("Occupied destination")
    source.rename(target)

def replace(path, checksum):
    time.sleep(0.5)
    ensure_single_hardlink(path)
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError("Manifest drift")
    m = _parse_json(raw.decode())
    live, old, new = (Path(m[k + "_path"]) for k in ("live", "old", "new"))
    def call(root, image, phase):
        script = root / "scripts/gov.py"
        ensure_single_hardlink(script)
        if hashlib.sha256(script.read_bytes()).hexdigest() != m[image]["files"]["scripts/gov.py"]:
            raise ValueError("Unverified entry point")
        args = (["--finalize-self-tx", path, "--decision", phase] if phase in ("committed", "rolled_back")
                else ["--self-check", "--manifest", path, "--phase", phase])
        subprocess.run([sys.executable, "-I", "-B", "-S", script, *args], check=True, timeout=90)
    with acquire_bot_lock(m["bot_dir"]) as lock:
        write_pending_intent(lock, tx_id=m["tx_id"], manifest_path=path, live_path=live, old_path=old)
        call(live, "before", "pre")
        retry(lambda: move(live, old))

        def restore():
            if os.path.lexists(live):
                raise ValueError("Occupied live path")
            call(old, "before", "rollback_check")
            move(old, live)

        decision = "rolled_back"
        try:
            retry(lambda: move(new, live))
        except OSError:
            retry(restore)
        else:
            try:
                call(live, "after", "post")
                decision = "committed"
            except (ValueError, OSError, subprocess.SubprocessError):
                call(old, "before", "rollback_check")
                retry(lambda: move(live, new))
                retry(lambda: move(old, live))
        if decision == "rolled_back":
            call(live, "before", "rollback_verify")
        call(live, "after" if decision == "committed" else "before", decision)
        ledger = Path(m["state_dir"]) / "tx" / (m["tx_id"] + ".json")
        for record in (path, ledger):
            ensure_single_hardlink(record)
            row = _parse_json(record.read_text(encoding="utf-8"))
            encoded = json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
            if hashlib.sha256(encoded).hexdigest() != _parse_json(sys.argv[3])[decision]:
                raise ValueError("Unconfirmed self transaction")
        if decision == "committed" and os.path.lexists(new.parent):
            raise ValueError("Stage cleanup incomplete")
        clear_pending_intent(lock)

if __name__ == "__main__":
    helper = Path(__file__)
    if helper.name != "replace.py" or helper.parent != Path(sys.argv[1]).parent:
        raise ValueError("Run the staged helper only")
    try:
        replace(Path(sys.argv[1]), sys.argv[2])
    finally:
        try:
            retry(helper.unlink)
        except OSError as exc:
            print("Helper cleanup warning:", exc, file=sys.stderr)
