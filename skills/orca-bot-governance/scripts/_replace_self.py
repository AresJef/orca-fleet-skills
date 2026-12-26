# <<<ORCA_FLEET_MANAGED:FLEET_FS_FRONT_START>>>
import ctypes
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


def canonical_no_link_path(path):
    path = validate_no_link_ancestors(path)
    resolved = path.resolve()
    if resolved != path:
        raise ValueError("Path changed during validation")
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


def verify_private_owner_acl(path):
    path = validate_no_link_ancestors(path)
    st = os.lstat(path)
    if os.name != "nt":
        if st.st_uid != os.geteuid() or st.st_mode & 0o022:
            raise PermissionError(path)
        return
    from ctypes import byref, c_void_p, c_ulong, c_ushort
    api, kernel = ctypes.windll.advapi32, ctypes.windll.kernel32
    owner, acl, descriptor, token = (c_void_p() for _ in range(4))
    kernel.GetCurrentProcess.restype = c_void_p
    try:
        if api.GetNamedSecurityInfoW(str(path), 1, 5, byref(owner), None, byref(acl),
                                     None, byref(descriptor)) or not acl.value:
            raise PermissionError(path)
        if not api.OpenProcessToken(c_void_p(kernel.GetCurrentProcess()), 8, byref(token)):
            raise ctypes.WinError()
        size = c_ulong()
        api.GetTokenInformation(token, 1, None, 0, byref(size))
        user = ctypes.create_string_buffer(size.value)
        if not api.GetTokenInformation(token, 1, user, size, byref(size)):
            raise ctypes.WinError()
        if not api.EqualSid(owner, c_void_p.from_buffer(user)):
            raise PermissionError(path)
        # Only the owner, LocalSystem and built-in Administrators may receive access.
        for index in range(c_ushort.from_address(acl.value + 4).value):
            ace = c_void_p()
            if not api.GetAce(acl, index, byref(ace)):
                raise ctypes.WinError()
            kind = ctypes.c_ubyte.from_address(ace.value).value
            if kind == 1:  # ACCESS_DENIED_ACE
                continue
            if kind != 0:
                raise PermissionError(path)
            sid = c_void_p(ace.value + 8)
            if not (api.EqualSid(owner, sid) or api.IsWellKnownSid(sid, 22)
                    or api.IsWellKnownSid(sid, 26)):
                raise PermissionError(path)
    finally:
        if token.value:
            kernel.CloseHandle(token)
        if descriptor.value:
            kernel.LocalFree(descriptor)


def ensure_private_dir(path):
    path = canonical_no_link_path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    verify_private_owner_acl(path)
    if os.name != "nt" and stat.S_IMODE(os.lstat(path).st_mode) != 0o700:
        os.chmod(path, 0o700)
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
    if ctypes.windll.kernel32.GetFileInformationByHandle(handle, info):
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
            self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            verify_private_owner_acl(self.path)
            if os.name != "nt" and os.fstat(self.fd).st_mode & 0o077:
                raise PermissionError("Lock file must be private")
            if os.name == "nt":
                import msvcrt
                os.lseek(self.fd, 0, 0)
                msvcrt.locking(self.fd, msvcrt.LK_LOCK if self.blocking else msvcrt.LK_NBLCK, 1)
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
        retry(lambda: move(new, live))
        try:
            call(live, "after", "post")
        except (ValueError, OSError, subprocess.SubprocessError):
            call(old, "before", "rollback_check")
            retry(lambda: move(live, new))
            retry(lambda: move(old, live))
            call(live, "before", "rollback_verify")
            decision = "rolled_back"
        else:
            decision = "committed"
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
