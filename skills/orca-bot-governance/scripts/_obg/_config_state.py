"""External configuration, immutable plan records and read-only transaction health."""
import json
import os
from pathlib import Path
import re
import time

import _target_ops as fs
from _shared import _fleet_common as common
from _shared import _orca_remote as remote


def runtime(script, config=None, state=None):
    config = config or os.getenv("ORCA_BOT_GOV_CONFIG")
    if config and Path(config).name == "config.json":
        config = Path(config).parent
    if config and Path(config).name == "overrides.json":
        raise ValueError("Read-only overrides")
    ctx = common.resolve_runtime_context(fs.PACKAGE, script, fs=fs, config_dir=config,
                                         state_dir=state or os.getenv("ORCA_BOT_GOV_STATE_DIR"))
    root = fs.backup_root()
    fs.require(not fs.paths_overlap(ctx.config_dir, root)
               and (ctx.state_dir == root.parent or not fs.paths_overlap(ctx.state_dir, root)),
               "Reserved backup directory")
    for path in (ctx.config_dir, ctx.state_dir):
        fs.require(not fs.paths_overlap(path, ctx.lock_root), "Reserved lock directory")
    return ctx


def unique_list(items):
    fs.require(isinstance(items, list) and all(isinstance(s, str) and s for s in items)
               and len(set(items)) == len(items), "Expected unique string list")
    return items


def validate_source(source, skill):
    kind = source["type"]
    fs.identifier(source["id"])
    allowed = {"id", "type", "subdir"}
    if kind == "github":
        allowed.update(("repo", "ref"))
        fs.require(re.fullmatch(r"[\w.-]+/[\w.-]+", source["repo"], re.ASCII), "Invalid repository")
        fs.validate_portable_relpath(source["repo"])
    else:
        fs.require(kind in ("local", "git") and Path(source["path"]).is_absolute(), "Invalid local source")
        fs.canonical_no_link_path(source["path"])
        allowed.add("path")
        if kind == "git":
            allowed.add("ref")
    if "ref" in source:
        fs.require(re.fullmatch(r"[\w][\w./-]*", source["ref"]) and ".." not in source["ref"],
                   "Invalid reference")
    if "subdir" in source:
        fs.portable(source["subdir"])
    if skill:
        allowed.update(("exec_files", "contract", "name"))
        if "name" in source:
            fs.identifier(source["name"])
        contract = source.get("contract", {})
        fs.require(isinstance(contract, dict) and contract.keys() <= {
            "kind", "requiredFiles", "strictFileSet", "forbidGlobalCollision"}, "Invalid contract")
        if "kind" in contract:
            fs.identifier(contract["kind"])
        for key in ("strictFileSet", "forbidGlobalCollision"):
            fs.require(type(contract.get(key, False)) is bool, "Expected boolean")
        for item in unique_list(source.get("exec_files", [])) + unique_list(contract.get("requiredFiles", [])):
            fs.portable(item)
    fs.require(source.keys() <= allowed, "Unknown source key")


def validate(obj, defaults):
    fs.require(isinstance(obj, dict) and obj.keys() <= defaults.keys(), "Unknown config key")
    for key, value in obj.items():
        fs.require(type(value) is type(defaults[key]), "Invalid config type: " + key)
        if key == "schemaVersion":
            fs.require(value == 1, "Invalid schema")
        elif key == "hosts":
            fs.require(unique_list(value), "Empty scope")
            for host in value:
                fs.identifier(host)
        elif key == "defaultTemplate":
            fs.identifier(value)
        elif key in ("templateSources", "skillSources"):
            fs.require(value or key == "skillSources", "Missing template sources")
            for source in value:
                validate_source(source, key == "skillSources")
            unique_list([s["id"] for s in value])
        elif key == "templateOverrides":
            for name, item in value.items():
                fs.identifier(name)
                fs.require(item.keys() == {"from", "use"} and item["use"] in unique_list(item["from"]),
                           "Invalid template override")
                for source in item["from"]:
                    fs.identifier(source)
        elif key == "minCliVersions":
            for tool, version in value.items():
                fs.identifier(tool)
                fs.require(fs.VERSION.fullmatch(version), "Invalid minimum version")
    return obj


def configuration(ctx, patch=None):
    defaults = fs.read_json(ctx.install_root / "assets/config.example.json")
    examples = defaults.pop("_examples", None)
    for path in (ctx.config_dir, ctx.config_location, ctx.config_dir / "overrides.json", ctx.state_dir):
        if fs.validate_no_link_ancestors(path).exists():
            fs.verify_private_owner_acl(path)
    raw = fs.optional_bytes(ctx.config_location)
    overlay = fs.optional_bytes(ctx.config_dir / "overrides.json")
    base = fs.loads_strict_json(raw.decode()) if raw is not None else defaults
    if isinstance(base, dict):
        fs.require(base.pop("_examples", examples) == examples, "Invalid example metadata")
    validate(base, defaults)
    overrides = validate(fs.loads_strict_json(overlay.decode()), defaults) if overlay is not None else {}
    old = common._merge(common._merge(defaults, base), overrides)
    changes = validate(patch if patch is not None else {}, defaults)
    merged, shadowed = common.apply_config_patch(base, changes, allowed_keys=changes, overrides=overrides)
    validate(merged, defaults)
    effective = validate(common._merge(common._merge(defaults, merged), overrides), defaults)
    for item in effective["templateOverrides"].values():
        fs.require(set(item["from"]) <= {s["id"] for s in effective["templateSources"]},
                   "Unknown template source")
    return dict(base=merged, effective=effective, overrides_shadowed_keys=shadowed,
                scope_boundary_changed=common.compute_scope_boundary_changed(old["hosts"], effective["hosts"]),
                fingerprint=fs.digest([fs.sha256_bytes(b) if b is not None else None for b in (raw, overlay)]))


def check_health(ctx):
    for directory in (ctx.lock_root, ctx.state_dir / "tx", fs.backup_root()):
        if not fs.validate_no_link_ancestors(directory).exists():
            continue
        fs.verify_private_owner_acl(directory)
        for file in sorted(directory.iterdir(), key=lambda entry: entry.name):
            if directory == ctx.lock_root:
                if re.fullmatch(r"bot_[a-f0-9]{16}\.pending\.json", file.name):
                    fs.validate_no_link_ancestors(file)
                    fs.ensure_single_hardlink(file)
                    try:
                        record = fs.loads_strict_json(file.read_text(encoding="utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        record = {}
                    raise fs.BotPendingIntentError(file, record if isinstance(record, dict) else {})
                continue
            if directory == fs.backup_root():
                record = fs.history(file.name)
                ledger = fs.ledger_path(record)
                if record["kind"] != "private_skill" or record["target_self"]:
                    fs.require(ledger.exists(), "Missing transaction ledger " + record["tx_id"])
                if ledger.exists():
                    fs.require(fs.read_json(ledger) == record, "Ledger mismatch")
            else:
                fs.require(file.suffix == ".json", "Unexpected ledger entry")
                record = fs.read_json(file)
                fs.require(not record.get("remote_intent"), "Unresolved remote transaction " + file.stem)
                fs.validate_manifest(record)
                fs.require(record["tx_id"] == file.stem, "Mismatched ledger ID")
                if record["env_id"] == "local":
                    fs.require(fs.history(file.stem) == record, "Missing local backup")
            fs.require(record["decision"] in fs.TERMINAL, "Unsettled transaction " + record["tx_id"])


def local_only(ctx):
    reason = None
    try:
        check_health(ctx)
        configuration(ctx)
        state = "ready" if ctx.config_location.exists() else "absent"
    except Exception as exc:
        state, reason = "blocked", f"{type(exc).__name__}: {exc}"
    try:
        remote.resolve_orca_bin()
        available = True
    except OSError:
        available = False
    workspaces, providers = [], []
    if available:
        try:
            rows = remote.run_orca_routed(["worktree", "list"], timeout=5)["worktrees"]
            workspaces = [r["id"] for r in rows if r.get("hostId") == "local" and r.get("id")]
            agents = remote.run_orca_routed(["agent", "installed"], timeout=5)["agents"]
            providers = [r["id"] for r in agents]
        except Exception:
            pass  # Optional local inventory never changes transaction health.
    return common.build_local_only_payload(package=fs.PACKAGE, install_mode=ctx.install_mode,
        config_path=ctx.config_location, config_state=state, blocked_reason=reason,
        orca_available=available, current_worktree=os.getenv("ORCA_WORKTREE_ID"),
        existing_workspaces=workspaces, installed_providers=providers)


def identity(ctx):
    return dict(caller=ctx.caller_identity, self_bot_id=ctx.self_bot_id, install_root=str(ctx.install_root),
                config=str(ctx.config_location), state=str(ctx.state_dir), locks=str(ctx.lock_root))


def plan(ctx, command, items, **metadata):
    record = dict(schemaVersion=1, command=command, identity=identity(ctx), items=items,
                  created_at=time.time(), **metadata)
    checksum = common.compute_plan_sha256(record)
    record["plan_sha256"] = checksum
    path = fs.ensure_private_dir(ctx.state_dir / "plans") / (checksum + ".json")
    fs.require(not path.exists(), "Plan already exists")
    fs.atomic_write_json(path, record, mode=0o400)
    return dict(status="dry_run_ready", plan_sha256=checksum, plan_file=str(path),
                targets=[dict(bot_id=item.get("bot_id"), tx_id=item["tx_id"], skill=item.get("skill"),
                              env_id=item["env_id"], expected=item["expected"]) for item in items],
                **metadata)


def approved(ctx, command, path):
    path = fs.canonical_no_link_path(path)
    fs.verify_private_owner_acl(path)
    record = fs.read_json(path)
    checksum = record.pop("plan_sha256")
    fs.require(isinstance(record["items"], list) and record["items"], "Missing plan targets")
    for row in record["items"]:
        fs.tx_root(row["tx_id"])
        expected = {"controller_config": "config", "soul": "soul", "private_skill": "skills"}[row["kind"]]
        if command in ("rollback", "cleanup-backups"):
            fs.require(row["action"] == command, "Recovery action mismatch")
        elif command == "rollout":
            fs.require(row["action"] == "sync" and expected != "config", "Invalid rollout step")
        else:
            fs.require(command == expected + " " + row["action"], "Plan action mismatch")
        if expected == "config" and command == "config apply":
            fs.require(row["config_dir"] == str(ctx.config_dir) and row["env_id"] == "local",
                       "Configuration path mismatch")
        if row.get("target_self"):
            fs.require(command == "skills sync" and row["env_id"] == "local"
                       and ctx.self_bot_id == row["bot_id"] and len(record["items"]) == 1,
                       "Invalid self plan")
    fs.require(checksum == common.compute_plan_sha256(record)
               and path == ctx.state_dir / "plans" / (checksum + ".json")
               and identity(ctx) == record["identity"] and command == record["command"]
               and type(record["schemaVersion"]) is int and record["schemaVersion"] == 1,
               "Invalid PlanRecord or changed identity")
    return dict(record, plan_sha256=checksum)


def config_request(ctx, config):
    return dict(kind="controller_config", action="apply", bot_id=ctx.self_bot_id or "global",
                config_dir=str(ctx.config_dir), text=json.dumps(config["base"], indent=2, ensure_ascii=False) + "\n")
