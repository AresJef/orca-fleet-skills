"""Runtime identity, external configuration and bounded read-only discovery."""
from copy import deepcopy
from dataclasses import dataclass
import hashlib
from itertools import combinations
import json
import os
from pathlib import Path
import re
import sys


class FleetIdentityError(ValueError):
    pass


@dataclass(frozen=True)
class RuntimeContext:
    caller_identity: str
    install_root: object
    config_location: Path
    install_mode: str
    config_dir: Path
    state_dir: Path
    lock_root: Path
    self_bot_id: object
    bot_home: object


def _under(path, root, fs):
    depth = len(root.parts)
    return len(path.parts) >= depth and all(
        fs.lexical_path_key(a) == fs.lexical_path_key(b)
        for a, b in zip(path.parts[:depth], root.parts))


def validate_external_paths(config_dir, state_dir, *, fs, install_root=None, bot_home=None,
                            home=None, backup_root=None):
    bots = Path(home or Path.home()) / ".orca/bots"
    forbidden = [bots.parent.parent / ".agents/skills"]
    roots = (config_dir, state_dir, install_root, backup_root)
    for first, second in combinations((root for root in roots if root is not None), 2):
        if fs.paths_overlap(first, second):
            raise ValueError("Configuration, state, installation and backup must be disjoint")
    if bot_home:
        forbidden.append(Path(bot_home) / "skills")
    for is_state, path in ((False, config_dir), (True, state_dir)):
        path = fs.canonical_no_link_path(path)
        if any(fs.paths_overlap(path, root) for root in forbidden):
            raise ValueError("Configuration overlaps a skill directory")
        if fs.paths_overlap(path, bots) and not _under(path, bots, fs):
            raise ValueError("Ambiguous bot directory")
        if fs.lexical_path_key(path) == fs.lexical_path_key(bots):
            raise ValueError("Reserved bot directory")
        for parent in (path, *path.parents):
            if os.path.lexists(parent / "SKILL.md"):
                raise ValueError("Path inside skill package")
            if (fs.lexical_path_key(parent.parent) == fs.lexical_path_key(bots)
                    or (bot_home and fs.lexical_path_key(parent) == fs.lexical_path_key(bot_home))):
                roots = ("SOUL.md", "MEMORY.md", "memory", "skills", "config")
                for name in roots if is_state else ("skills",):
                    if fs.paths_overlap(path, parent / name):
                        raise ValueError("Reserved bot path")


def resolve_runtime_context(pkg_name, script_file, *, fs, config_dir=None, state_dir=None,
                            env=None, skip_file_identity=False):
    env = os.environ if env is None else env
    home = Path(env.get("USERPROFILE" if os.name == "nt" else "HOME") or Path.home())
    bots = home / ".orca/bots"
    install = bot = identity = None
    script = Path(script_file or "")
    if not skip_file_identity:
        # Walk lexically from the top. Never stat a virtual member inside a zip.
        for parent in reversed(script.parents):
            if parent.suffix.lower() == ".zip" and not parent.is_dir():
                skip_file_identity = True
                break
    if not skip_file_identity:
        if not script.is_absolute():
            raise FleetIdentityError("ABSOLUTE_SCRIPT_REQUIRED")
        if ".." in script.parts:
            raise FleetIdentityError("INVALID_SCRIPT_PATH")
        prefix = Path(*script.parts[:len(bots.parts)])
        if _under(script, bots, fs):
            try:
                bot = prefix / script.parts[len(prefix.parts)]
                identity = fs.read_strict_json(bot / "bot.json", require_single_link=True)["id"]
                if not isinstance(identity, str) or not identity.strip():
                    raise ValueError()
            except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
                raise FleetIdentityError("SELF_BOT_IDENTITY_CORRUPT") from exc
        script = fs.canonical_no_link_path(script)
        install = next((p.parent for p in script.parents if p.name == "scripts"), script.parent)
    if bot:
        config, state = bot / "config", bot / "state"
    elif os.name == "nt":
        config, state = Path(env["APPDATA"]), Path(env["LOCALAPPDATA"])
    else:
        config = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
        state = Path(env.get("XDG_STATE_HOME") or home / ".local/state")
    prefix = pkg_name.upper().replace("-", "_")
    config = Path(config_dir or env.get(prefix + "_CONFIG_DIR") or config / pkg_name)
    state = Path(state_dir or env.get(prefix + "_STATE_DIR") or state / pkg_name)
    if not config.is_absolute() or not state.is_absolute():
        raise ValueError("Absolute external paths required")
    validate_external_paths(config, state, fs=fs, install_root=install, bot_home=bot, home=home)
    mode = "bot" if bot else "global"
    caller = env.get("ORCA_BOT_ID") or identity or "global"
    return RuntimeContext(caller, install, config / "config.json", mode, config,
                          state, fs.default_lock_root(), identity, bot)


def _leaves(obj, prefix=()):
    for key, value in obj.items():
        path = prefix + (key,)
        if isinstance(value, dict) and value:
            yield from _leaves(value, path)
        else:
            yield path


def _shadowed(changes, overrides):
    masks = []
    for path in _leaves(overrides):
        value = overrides
        current = changes
        for key in path:
            value = value[key]
            if isinstance(current, dict):
                current = current.get(key)
        if value != {} or not isinstance(current, dict):
            masks.append(path)
    return sorted(".".join(p) for p in _leaves(changes)
                  if any(p[:len(m)] == m or m[:len(p)] == p for m in masks))


def _merge(base, patch):
    result = deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def _validate(obj, allowed):
    if not isinstance(obj, dict):
        raise ValueError("Configuration must be an object")
    if isinstance(allowed, dict):
        keys = set(_leaves(allowed))
    else:
        keys = {tuple(k.split(".")) for k in allowed}
    for path in _leaves(obj):
        if not all(isinstance(part, str) for part in path) or not any(
                path == key[:len(path)] for key in keys):
            raise ValueError("Unknown key: " + ".".join(map(str, path)))


def apply_config_patch(base_config, patch, *, allowed_keys=None, overrides=None):
    """Return (new base, masked paths). Null stays explicit and arrays replace."""
    _validate(patch, base_config if allowed_keys is None else allowed_keys)
    return _merge(base_config, patch), _shadowed(patch, overrides or {})


def load_effective_config(config_dir, defaults, *, fs, allowed_keys=None):
    def read(name, optional=False):
        try:
            obj = fs.read_strict_json(Path(config_dir) / name, require_single_link=True)
        except FileNotFoundError:
            if optional:
                return {}
            raise
        _validate(obj, defaults if allowed_keys is None else allowed_keys)
        return obj

    base = read("config.json")
    overrides = read("overrides.json", True)
    return dict(base_config=base, overrides=overrides, effective=_merge(_merge(defaults, base), overrides),
                overrides_shadowed_keys=_shadowed(base, overrides))


def canonical_json_bytes(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode()


def compute_plan_sha256(obj):
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def compute_scope_boundary_changed(old_scope, new_scope):
    """A false result says nothing about installed schedules."""
    return canonical_json_bytes(old_scope) != canonical_json_bytes(new_scope)


def default_iana_timezone():
    """Prefer an explicit zone, then POSIX system configuration, then UTC."""
    def candidates():
        yield os.getenv("TZ", "").removeprefix(":")
        if os.name == "posix":
            try:
                local = str(Path("/etc/localtime").resolve(strict=True))
                yield local.partition("/zoneinfo/")[2]
            except (OSError, RuntimeError):
                pass
            try:
                yield Path("/etc/timezone").read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                pass

    for name in candidates():
        if name == "UTC":
            return name
        if not re.fullmatch(
                r"(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|Europe|Indian|Pacific)"
                r"(?:/[A-Za-z_][A-Za-z_-]{0,13}){1,2}|Etc/(?:UTC|GMT(?:[+-](?:[0-9]|1[0-4]))?)",
                name):
            continue
        # Check actual zone files where available. Windows may have no tzdb.
        database = Path("/usr/share/zoneinfo")
        if os.name == "posix" and database.is_dir() and not (database / name).is_file():
            continue
        return name
    return "UTC"


def build_local_only_payload(*, package, install_mode, config_path, config_state,
                             blocked_reason=None, os_platform=None, host_timezone=None,
                             orca_available=False, current_worktree=None, existing_workspaces=(),
                             installed_providers=(), extra=None):
    if install_mode not in ("bot", "global") or config_state not in ("absent", "ready", "blocked"):
        raise ValueError("Invalid local state")
    if (config_state == "blocked") != bool(blocked_reason):
        raise ValueError("Inconsistent blocked reason")
    result = dict(package=package, install_mode=install_mode, config_path=str(config_path),
                  config_state=config_state, blocked_reason=blocked_reason,
                  os_platform=os_platform or sys.platform, host_timezone=host_timezone or default_iana_timezone(),
                  orca_available=orca_available, current_worktree=current_worktree,
                  existing_workspaces=list(existing_workspaces), installed_providers=list(installed_providers))
    if extra is not None:
        if result.keys() & extra.keys():
            raise ValueError("Reserved local key")
        result["extra"] = extra
    return result


def validate_survey_projection(obj):
    keys = {"schema_version", "hosts", "selected_hosts", "unreachable_hosts", "remote_python_status",
            "os_platform", "host_timezone", "install_mode", "current_worktree", "existing_workspaces",
            "installed_providers", "surveyed_at"}
    fields = {"id", "kind", "name", "platform", "machineName", "selector", "online", "status",
              "hostId", "provider", "version", "available", "path", "python_exe", "reason",
              "displayName", "projectId", "repoId", "needs_verification"}
    if not isinstance(obj, dict) or obj.keys() - keys:
        raise ValueError("Unexpected survey field")
    def check_record(row):
        if not isinstance(row, dict) or row.keys() - fields:
            raise ValueError("Unexpected survey record")
        if any(isinstance(v, (list, dict)) for v in row.values()):
            raise ValueError("Nested survey record")
        if "kind" in row and row["kind"] not in ("local", "environment"):
            raise ValueError("Unsupported host kind")

    for key, value in obj.items():
        if key in ("hosts", "selected_hosts", "unreachable_hosts"):
            if not isinstance(value, list):
                raise ValueError("Expected host list")
            for row in value:
                if isinstance(row, dict):
                    check_record(row)
                    if row.get("kind") not in ("local", "environment"):
                        raise ValueError("Missing host kind")
                    row = row.get("id")
                elif key == "hosts":
                    raise ValueError("Expected host record")
                if not isinstance(row, str) or not row.strip() or any(c in row for c in '{}[]"\r\n'):
                    raise ValueError("Invalid host id")
        elif isinstance(value, dict):
            check_record(value)
        elif isinstance(value, list):
            for item in value:
                if not isinstance(item, str):
                    check_record(item)
    canonical_json_bytes(obj)
    return obj


def http_fetch_url(url, *, allowed_hosts, etag=None, token=None, timeout=15.0, max_bytes=5*1024*1024):
    import ssl
    from urllib.error import HTTPError
    from urllib.parse import urljoin, urlsplit
    from urllib.request import build_opener, HTTPRedirectHandler, HTTPSHandler, Request

    class ManualRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    if max_bytes < 0:
        raise ValueError("Negative response limit")
    opener = build_opener(ManualRedirect(), HTTPSHandler(context=ssl.create_default_context()))
    origin = urlsplit(url).netloc
    for _ in range(6):
        parts = urlsplit(url)
        if (parts.scheme != "https" or not parts.hostname or parts.hostname not in allowed_hosts
                or parts.username is not None or parts.port not in (None, 443)):
            raise ValueError("Untrusted HTTPS endpoint")
        request = Request(url)
        if token and parts.netloc == origin:
            request.add_header("Authorization", "Bearer " + token)
        if etag:
            request.add_header("If-None-Match", etag)
        try:
            response = opener.open(request, timeout=timeout)
        except HTTPError as exc:
            response = exc
        with response:
            if response.code in (301, 302, 303, 307, 308):
                url = urljoin(url, response.headers["Location"])
                continue
            body = b"" if response.code == 304 else response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("Response too large")
            return dict(status=response.code, data=body, etag=response.headers.get("ETag"),
                        retry_after=response.headers.get("Retry-After"))
    raise ValueError("Too many redirects")
