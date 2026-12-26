"""External configuration and root-specific state."""
import os
import platform
from pathlib import Path
import re
import sys
import uuid

import restore_bot as fs
from _shared import _fleet_common as common

PACKAGE = "orca-bot-backup"
SCRIPT = Path(__file__).absolute().parents[1] / "bot_backup.py"
DEFAULTS = fs.read_strict_json(SCRIPT.parents[1] / "assets/config.example.json", require_single_link=True)


def context(args):
    return common.resolve_runtime_context(PACKAGE, SCRIPT, fs=fs, config_dir=args.config_dir,
                                          state_dir=args.state_dir)


def optional(path, default=None):
    try:
        value = fs.read_strict_json(path, require_single_link=True)
        if not isinstance(value, dict):
            raise ValueError("INVALID_JSON_OBJECT")
        return value
    except FileNotFoundError:
        return default


def validate(ctx, data, partial=False):
    def check(obj, template):
        if type(obj) is not dict or obj.keys() - template.keys():
            raise ValueError("INVALID_CONFIG_KEYS")
        for key, value in obj.items():
            if type(value) is not type(template[key]):
                raise ValueError("INVALID_CONFIG_TYPE")
            if isinstance(value, dict):
                check(value, template[key])
            if type(value) is int and value <= 0:
                raise ValueError("INVALID_CONFIG_RANGE")
    check(data, DEFAULTS)
    if not partial and (data.get("schemaVersion") != 2 or not data.get("backupRoot")):
        raise ValueError("ABSOLUTE_BACKUP_ROOT_REQUIRED")
    if (data.get("schemaVersion", 2) != 2 or data.get("alertOnFailure", True) is not True
            or data.get("maxConcurrentHosts", 4) > 32
            or tuple(data.get("conflictSuffixes", fs.CONFLICT_SUFFIXES)) != fs.CONFLICT_SUFFIXES):
        raise ValueError("INVALID_SAFETY_POLICY")
    hosts = data.get("hosts", ["local"])
    if (not hosts or not all(isinstance(key, str) and key.strip() and not key.startswith("-")
                             for key in hosts) or len(set(hosts)) != len(hosts)):
        raise ValueError("INVALID_HOSTS")
    for entry in data.get("binaryAllowlist", []):
        if (not isinstance(entry, dict) or set(entry) != {"relPath", "sha256"}
                or not isinstance(entry["sha256"], str) or not re.fullmatch("[0-9a-f]{64}", entry["sha256"])
                or not isinstance(entry["relPath"], str)):
            raise ValueError("INVALID_BINARY_EXCEPTION")
        fs.plan_restore_paths(set(("SOUL.md", entry["relPath"])))
    if "backupRoot" in data:
        root = Path(data["backupRoot"])
        if not root.is_absolute():
            raise ValueError("ABSOLUTE_BACKUP_ROOT_REQUIRED")
        root = fs.canonical_no_link_path(root)
        if (fs.paths_overlap(root, Path.home() / ".orca/bots") or fs.paths_overlap(root, ctx.lock_root)
                or root.exists() and not root.is_dir()):
            raise ValueError("INVALID_BACKUP_ROOT")
        common.validate_external_paths(ctx.config_dir, ctx.state_dir, fs=fs, install_root=ctx.install_root,
                                       bot_home=ctx.bot_home, backup_root=root)


def views(ctx, patch=None):
    base = optional(ctx.config_location)
    overrides = optional(ctx.config_dir / "overrides.json", {})
    validate(ctx, overrides, True)
    if base is not None:
        validate(ctx, base)
    if patch is None and base is None:
        if ctx.config_location.exists() or overrides:
            raise ValueError("INVALID_CONFIG")
        raise FileNotFoundError("MISSING_CONFIG")
    if patch is not None:
        validate(ctx, patch, True)
    draft, shadow = common.apply_config_patch(base or DEFAULTS, patch if patch is not None else base,
                                              allowed_keys=DEFAULTS, overrides=overrides)
    validate(ctx, draft)
    merged, _ = common.apply_config_patch(DEFAULTS, draft)
    effective, _ = common.apply_config_patch(merged, overrides)
    validate(ctx, effective)
    return dict(original=base, base_config=draft, overrides=overrides, effective=effective,
                overrides_shadowed_keys=shadow)


def partition(ctx, root):
    key = fs.sha256_bytes(fs.canonical_lock_key_path(root).encode())[:16]
    return fs.canonical_no_link_path(ctx.state_dir / "roots" / key)


def writer(ctx):
    if ctx.self_bot_id:
        return "bot:" + ctx.self_bot_id
    identity = optional(ctx.state_dir / "host-uid.json")
    if identity is not None:
        fs.require(re.fullmatch("[a-f0-9]{32}", identity["uid"]), "INVALID_HOST_UID")
        return "global:" + identity["uid"]
    # A read-only plan needs the same provisional ID across separate CLI invocations.
    node = uuid.getnode()
    hardware = node if not node & (1 << 40) else platform.node()
    seed = f"{sys.platform}:{hardware}:{Path.home()}"
    return "global:" + fs.sha256_bytes(seed.encode())[:32]


def persist_writer(ctx, expected):
    if ctx.self_bot_id:
        return
    fs.ensure_private_dir(ctx.state_dir)
    path = ctx.state_dir / "host-uid.json"
    if not path.exists():
        fs.atomic_write_json(path, dict(uid=expected.split(":")[1]))
    fs.require(writer(ctx) == expected, "WRITER_CHANGED")


def boundary(ctx, root):
    return dict(canonical_python=str(Path(sys.executable).resolve()), canonical_script=str(SCRIPT),
                config_dir=str(ctx.config_dir), state_dir=str(ctx.state_dir), lock_root=str(ctx.lock_root),
                installer_scope=ctx.self_bot_id or "global", expected_mode=ctx.install_mode,
                writer_identity=writer(ctx), canonical_backup_root=fs.canonical_lock_key_path(root))
