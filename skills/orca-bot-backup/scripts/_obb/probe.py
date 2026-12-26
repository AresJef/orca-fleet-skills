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

import contextlib
import sqlite3

ROOTS = ("SOUL.md", "MEMORY.md", "memory", "skills", "config")
SECRET = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|(?:sk-|gh[opusr]_|xox[baprs]-)[\w-]{8,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}|Bearer\s+[\w.+/=-]{8,}"
    r"|[\w.-]*(?:password|passwd|secret|api[_-]?key|access[_-]?key|token|credential)"
    r"""["']?\s*[:=]\s*(?:["'][^"'\r\n]{3,}["']|[\w+/@=-]{8,}(?=\s|$|[,;]))""", re.I)
ASSIGNMENT = re.compile(r"""[\w.-]+["']?\s*[:=]\s*["']?([A-Za-z0-9+/=_-]{24,})""")


def sensitive(text):
    if SECRET.search(text):
        return True
    for match in ASSIGNMENT.finditer(text):
        value = match[1]
        if (not value.startswith("/") and len(set(value)) >= 15 and not re.fullmatch("[a-f0-9]{64}", value)
                and (any(ch.isdigit() for ch in value) or not value.isupper())):
            return True
    return False


CREDENTIAL_KEY = re.compile(
    r"(?:password|passwd|secret|api[_-]?key|access[_-]?key|token|credential)s?$", re.I)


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
                if sensitive(key):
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
    if os.name == "nt":
        base = Path(os.environ["APPDATA"])
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    folder = Path(os.getenv("ORCA_USER_DATA_PATH") or base / "orca")
    path = canonical_no_link_path(folder / "profile-state.db")
    if not path.exists():
        return None
    ensure_single_hardlink(path)
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        profiles = db.execute("SELECT id FROM profiles WHERE active=1").fetchall()
        if len(profiles) != 1:
            raise ValueError("AMBIGUOUS_PROFILE")
        return profiles[0][0]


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
        if not isinstance(record, dict) or record.get("profileId", profile) != profile:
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
