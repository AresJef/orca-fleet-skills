"""External state, approvals, and write-ahead records for reversible changes."""
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
import uuid

from _shared import _fleet_common as common, _fleet_fs as fs

PACKAGE = "orca-fleet-ops"
digest = common.compute_plan_sha256
MODULES = {"skills", "ai_cli", "safety_baseline", "orca_settings"}
FIELDS = {"schemaVersion", "hosts", "modules", "migration", "skills", "plugins",
          "aiCliStates", "safetyBaseline", "orcaSettings", "baselineValues", "examples"}
DECISIONS = {"pending", "verified_committed", "rolled_back", "recovery_required"}


class RecoveryRequired(RuntimeError):
    pass


def public_path(path):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Absolute path without traversal required")
    bots = fs.lexical_path_key(Path.home() / ".orca/bots")
    key = fs.lexical_path_key(path)
    if key.startswith(bots + os.sep) and "skills" in key[len(bots):].casefold().split(os.sep):
        raise ValueError("Private skills are outside the operation scope")
    return path


def context(args, script, virtual=False):
    for key in ("config_dir", "state_dir"):
        path = getattr(args, key, None) or os.getenv("ORCA_FLEET_OPS_" + key.upper())
        if path:
            public_path(path)
    for key in ("APPDATA", "LOCALAPPDATA") if os.name == "nt" else ("XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        if os.getenv(key):
            public_path(os.environ[key])
    public_path(fs.default_lock_root())
    return common.resolve_runtime_context(PACKAGE, script, fs=fs, config_dir=args.config_dir,
                                          state_dir=args.state_dir, skip_file_identity=virtual)


def read(path, default=None):
    try:
        return fs.read_strict_json(public_path(path), require_single_link=True)
    except FileNotFoundError:
        return default


def save(path, value):
    fs.ensure_private_dir(path.parent)
    fs.atomic_write_json(path, value)


def encoded(obj):
    return (json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


def validate(config, partial=False):
    if not isinstance(config, dict) or config.keys() - FIELDS - ({"external_command", "localVenv"} if partial else set()):
        raise ValueError("Invalid configuration keys")
    if not partial or "schemaVersion" in config:
        if type(config.get("schemaVersion")) is not int or config["schemaVersion"] != 1:
            raise ValueError("Unsupported schemaVersion")
    flags = config.get("modules", {})
    if (not isinstance(flags, dict) or flags.keys() - MODULES or (not partial and flags.keys() != MODULES)
            or any(type(v) is not bool for v in flags.values())):
        raise ValueError("Invalid module switches")
    hosts = config.get("hosts", {})
    if not isinstance(hosts, dict) or hosts.keys() - {"selected", "exclude"}:
        raise ValueError("Invalid host scope")
    for values in (*hosts.values(), config.get("safetyBaseline", []), config.get("orcaSettings", [])):
        if (not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values)
                or len(set(values)) != len(values)):
            raise ValueError("Expected unique names")
    if not partial and not set(hosts.get("selected", [])) - set(hosts.get("exclude", [])):
        raise ValueError("Empty host selection")
    for key in ("aiCliStates", "baselineValues", "localVenv", "external_command"):
        if key in config and not isinstance(config[key], dict):
            raise ValueError("Expected object: " + key)
    if any(state not in ("active", "paused", "disabled") for state in config.get("aiCliStates", {}).values()):
        raise ValueError("Unknown CLI state")
    for key in ("skills", "plugins"):
        rows = config.get(key, [])
        if not isinstance(rows, list):
            raise ValueError("Expected list: " + key)
        names = set()
        for row in rows:
            name = row.get("name") if isinstance(row, dict) else None
            if not name or not re.fullmatch(r"[\w@][\w.@+-]*", name) or name.casefold() in names:
                raise ValueError("Invalid or duplicate registration")
            names.add(name.casefold())
            if key == "skills" and row.get("source") not in (
                    "local_only", "ignored", "github_release", "zip", "orca_bundled", "external_command"):
                raise ValueError("Unknown skill source")
    migration = config.get("migration")
    if migration is not None and (not isinstance(migration, dict) or migration.get("stage") not in (1, 2)
            or not isinstance(migration.get("selected"), dict)
            or not re.fullmatch("[a-f0-9]{64}", migration.get("id", ""))):
        raise ValueError("Invalid migration")
    command = config.get("external_command", {})
    if command and (type(command.get("enabled")) is not bool
                    or command.keys() - {"enabled", "argv", "affected_skills"}):
        raise ValueError("Invalid external command declaration")
    if command.get("enabled") and not all(
            isinstance(command.get(field), list) and command[field]
            and all(isinstance(arg, str) and arg for arg in command[field])
            for field in ("argv", "affected_skills")):
        raise ValueError("Incomplete external command")
    for name, spec in config.get("localVenv", {}).items():
        if not isinstance(spec, dict) or any(not isinstance(spec.get(k), list) or not spec[k]
                                              for k in ("rebuild", "verify")):
            raise ValueError("Invalid environment contract: " + name)
    for values in config.get("baselineValues", {}).values():
        if not isinstance(values, dict) or any(type(v) not in (str, int, bool) for v in values.values()):
            raise ValueError("Expected scalar baseline values")
    return config


def effective(base, overlay):
    validate(base)
    validate(overlay, True)
    merged, _ = common.apply_config_patch(base, overlay, allowed_keys=overlay)
    validate({k: v for k, v in merged.items() if k in FIELDS})
    return merged


def ledger(ctx, identifier):
    if not re.fullmatch("[a-f0-9]{32}", identifier):
        raise ValueError("Invalid transaction id")
    return ctx.state_dir / "transactions" / (identifier + ".json")


def load_record(ctx, path):
    item = read(path)
    if (not isinstance(item, dict) or item.get("decision") not in DECISIONS
            or item.get("tx_id") != path.stem or path != ledger(ctx, path.stem)
            or digest(item["intent"]) != item["intent_sha256"]
            or not isinstance(item["intent"]["changes"], list)):
        raise ValueError("Damaged transaction: " + path.name)
    intent = item["intent"]
    changes = intent["changes"]
    external = item.get("phase") == "external"
    if (not isinstance(item.get("post"), dict) or (not changes and not external)
            or intent.get("state_dir") != str(ctx.state_dir)
            or intent.get("command") not in ("setup-apply", "skills-apply", "skills-migrate", "baseline-apply", "schedule-apply")
            or (item["decision"] == "verified_committed" and set(item["post"]) != set(map(str, range(len(changes)))))):
        raise ValueError("Incomplete transaction: " + path.name)
    for row in changes:
        validate_target(intent, public_path(row["path"]))
    return item


def validate_target(intent, path):
    home = Path.home()
    command = intent["command"]
    if command in ("setup-apply", "skills-migrate") and path in (
            Path(intent["config_dir"]) / "config.json", Path(intent["config_dir"]) / "config.prev.json"):
        return
    if command == "baseline-apply" and path in (home / ".codex/config.toml", home / ".claude/settings.json"):
        return
    if command in ("skills-apply", "skills-migrate") and not path.name.startswith("."):
        if path.parent in [home / tool / "skills" for tool in (".agents", ".codex", ".claude", ".gemini")]:
            fs.validate_portable_relpath(path.name)
            return
    raise ValueError("Transaction target outside managed scope")


def configuration(ctx):
    folder = fs.validate_no_link_ancestors(ctx.state_dir / "transactions")
    if folder.exists():
        for path in folder.iterdir():
            item = load_record(ctx, path)
            if item["decision"] in ("pending", "recovery_required"):
                raise ValueError("Unresolved transaction pins config.prev.json: " + path.stem)
    prev = ctx.config_dir / "config.prev.json"
    if os.path.lexists(prev):
        validate(read(prev))
    overlay = read(ctx.config_dir / "overrides.json", {})
    validate(overlay, True)
    if not os.path.lexists(ctx.config_location):
        return None, overlay, None
    base = read(ctx.config_location)
    return base, overlay, effective(base, overlay)


def image(path):
    """Full recovery identity includes modes and virtual environments, without following links."""
    fs.validate_no_link_ancestors(public_path(path).parent)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if fs.is_link_or_reparse(path):
        if os.name == "nt" and getattr(info, "st_reparse_tag", 0) != stat.IO_REPARSE_TAG_MOUNT_POINT:
            raise ValueError("Not a directory junction")
        return dict(kind="link", target=os.readlink(path))
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISREG(info.st_mode):
        fs.ensure_single_hardlink(path)
        return dict(kind="file", sha256=fs.sha256_file(path), mode=mode)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Unsupported file type")
    children = [(p.name, image(p)) for p in sorted(path.iterdir())]
    return dict(kind="tree", sha256=digest(children), mode=mode)


def file_snapshot(path):
    fs.validate_no_link_ancestors(path)
    if os.path.lexists(path):
        fs.ensure_single_hardlink(path)
    return image(path)


class Plan:
    def __init__(self, ctx, command):
        self.ctx = ctx
        self.changes = []
        self.actions = []
        self.batch = []
        self.rebuilds = {}
        self.after = None
        self.verify = None
        self.details = dict(command=command, config_dir=str(ctx.config_dir), state_dir=str(ctx.state_dir),
                            recovery="Restore only verified post-images. Preserve conflicts for manual recovery.")
        self.inputs = {name: file_snapshot(ctx.config_dir / name)
                       for name in ("config.json", "config.prev.json", "overrides.json")
                       if command != "rollback"}

    def change(self, path, expected, action):
        validate_target(self.details, path)
        if any(row["path"] == str(path) for row in self.changes):
            raise ValueError("Duplicate target")
        self.changes.append(dict(path=str(path), before=image(path), expected=expected))
        self.actions.append(action)

    def in_place(self, path, expected):
        fs.validate_no_link_ancestors(path)
        if not path.is_dir() or os.path.lexists(path / ".venv"):
            raise ValueError("Native update needs an existing plain directory")
        self.change(path, dict(expected_tree_sha256=expected, in_place=True), None)

    def file(self, path, data, mode=0o600, original=None):
        before = file_snapshot(path)
        if original is not None and (not before or before["sha256"] != fs.sha256_bytes(original)):
            raise ValueError("Source changed")
        expected = dict(kind="file", mode=mode if os.name != "nt" else 0o666,
                        sha256=fs.sha256_bytes(data))
        if before == expected:
            return

        def write():
            if not path.parent.exists():
                fs.ensure_private_dir(path.parent)
            fs.atomic_write_bytes(path, data, mode=mode)
            if image(path) != expected:
                raise RecoveryRequired("File verification failed")

        self.change(path, expected, write)
        if self.changes[-1]["before"] != before:
            raise ValueError("File changed during planning")

    def config(self, value):
        validate(value)
        path = self.ctx.config_location
        if self.inputs["config.json"]:
            old = path.read_bytes()
            if fs.sha256_bytes(old) != self.inputs["config.json"]["sha256"]:
                raise ValueError("Configuration changed")
            if fs.loads_strict_json(old.decode()) == value:
                return
            self.file(path.with_name("config.prev.json"), old)
        self.file(path, encoded(value))

    def preview(self):
        return dict(**self.details, changes=self.changes, inputs=self.inputs)


def backup_path(ctx, tx_id, index, row):
    path = Path(row["path"])
    if row["before"] and row["before"]["kind"] == "file":
        return ctx.state_dir / "backups" / tx_id / str(index)
    return path.with_name(f".ofo-old-{tx_id}-{index}")


def restore(ctx, record, check_only=False):
    changes = record["intent"]["changes"]
    tx_id = record["tx_id"]
    for index in reversed(range(len(changes))):
        row = changes[index]
        path = public_path(row["path"])
        before = row["before"]
        current = image(path)
        if current == before and record["decision"] != "verified_committed":
            continue
        if str(index) not in record["post"] or current != record["post"][str(index)]:
            raise RecoveryRequired("Post-image conflict: " + str(path))
        backup = backup_path(ctx, tx_id, index, row)
        if before and image(backup) != before:
            raise RecoveryRequired("Backup mismatch: " + str(backup))
        if check_only:
            continue
        if image(path) != current:
            raise RecoveryRequired("Concurrent edit: " + str(path))
        if before and before["kind"] == "file":
            fs.atomic_write_bytes(path, backup.read_bytes(), mode=before["mode"])
        else:
            if current:
                displaced = path.with_name(f".ofo-reverted-{tx_id}-{index}")
                if os.path.lexists(displaced):
                    raise RecoveryRequired("Recovery slot occupied")
                path.rename(displaced)
            if before:
                backup.rename(path)
        if image(path) != before:
            raise RecoveryRequired("Restore verification failed")


def rollback_plan(ctx, identifier):
    path = ledger(ctx, identifier)
    record = load_record(ctx, path)
    if record["intent"]["config_dir"] != str(ctx.config_dir):
        raise ValueError("Wrong configuration root for recovery")
    if record.get("expired") or record["decision"] == "rolled_back" or not record["intent"]["changes"]:
        raise ValueError("No reversible transaction")
    try:
        restore(ctx, record, True)
    except Exception as exc:
        raise RecoveryRequired(str(exc)) from exc
    plan = Plan(ctx, "rollback")
    plan.details.update(tx_id=identifier, targets=record["intent"]["changes"], record_sha256=digest(record))

    def undo():
        record["decision"] = "pending"
        save(path, record)
        try:
            restore(ctx, record)
        except Exception:
            record["decision"] = "recovery_required"
            save(path, record)
            raise
        record["decision"] = "rolled_back"
        save(path, record)
        return 0, dict(status="rolled_back", tx_id=identifier, changed_any=True)

    plan.after = undo
    return plan


def commit(plan):
    ctx = plan.ctx
    tx_id = uuid.uuid4().hex
    path = ledger(ctx, tx_id)
    intent = plan.preview()
    record = dict(tx_id=tx_id, decision="pending", intent=intent, intent_sha256=digest(intent),
                  created_at=time.time(), post={})
    if os.path.lexists(path):
        raise ValueError("Transaction already exists")
    save(path, record)
    try:
        for i, (row, action) in enumerate(zip(plan.changes, plan.actions)):
            if plan.inputs.get("overrides.json") != file_snapshot(ctx.config_dir / "overrides.json"):
                raise ValueError("Override changed before commit")
            target = Path(row["path"])
            before = row["before"]
            if image(target) != before:
                raise RecoveryRequired("Target changed before commit")
            if before:
                backup = backup_path(ctx, tx_id, i, row)
                if os.path.lexists(backup):
                    raise RecoveryRequired("Backup already exists")
                if before["kind"] == "file":
                    fs.ensure_private_dir(backup.parent)
                    fs.atomic_write_bytes(backup, target.read_bytes(), mode=before["mode"])
                elif action is None:
                    shutil.copytree(target, backup, symlinks=True)
                else:
                    target.rename(backup)
                    record["post"][str(i)] = None
                    save(path, record)
                if image(backup) != before:
                    raise RecoveryRequired("Backup changed")
            if action is None:
                continue
            if image(target) != (before if before and before["kind"] == "file" else None):
                raise RecoveryRequired("Concurrent target change")
            if target == ctx.config_location and file_snapshot(target) != plan.inputs["config.json"]:
                raise RecoveryRequired("Configuration changed before replacement")
            action()
            actual = image(target)
            if row["expected"].get("kind") == "file" and actual != row["expected"]:
                raise RecoveryRequired("Unexpected file post-image")
            record["post"][str(i)] = actual
            save(path, record)
            if target in plan.rebuilds:
                rebuild, matches = plan.rebuilds[target]
                try:
                    rebuild()
                finally:
                    if not matches():
                        raise RecoveryRequired("Unexpected change outside virtual environment")
                    record["post"][str(i)] = image(target)
                    save(path, record)
        for execute in plan.batch:
            execute()
        for i, row in enumerate(plan.changes):
            if row["expected"].get("in_place"):
                record["post"][str(i)] = image(Path(row["path"]))
                save(path, record)
        if plan.verify:
            plan.verify()
        for i, row in enumerate(plan.changes):
            if image(Path(row["path"])) != record["post"][str(i)]:
                raise RecoveryRequired("Post-image changed")
        if file_snapshot(ctx.config_dir / "overrides.json") != plan.inputs["overrides.json"]:
            raise ValueError("Override changed during commit")
        record["decision"] = "verified_committed"
        save(path, record)
    except Exception as exc:
        try:
            if isinstance(exc, RecoveryRequired):
                raise exc
            restore(ctx, record, True)
            restore(ctx, record)
            record["decision"] = "rolled_back"
            save(path, record)
            return 1, dict(status="rolled_back", error=str(exc), tx_id=tx_id)
        except Exception as conflict:
            record["decision"] = "recovery_required"
            save(path, record)
            raise RecoveryRequired(f"{tx_id}: {conflict}") from exc
    result = dict(status="verified_committed", tx_id=tx_id, changed_any=True)
    try:
        rotate(ctx)
    except (OSError, ValueError) as exc:
        result["retention_warning"] = str(exc)
    return 0, result


def rotate(ctx):
    # Only expire confirmed recoverable records. Never sweep unmatched directories.
    records = []
    for path in (ctx.state_dir / "transactions").iterdir():
        item = load_record(ctx, path)
        if item["decision"] == "verified_committed" and item.get("phase") != "external" and not item.get("expired"):
            records.append(item)
    records.sort(key=lambda r: r["created_at"], reverse=True)
    for item in records[5:]:
        identifier = item["tx_id"]
        backups = []
        for index, row in enumerate(item["intent"]["changes"]):
            if row["before"]:
                backup = backup_path(ctx, identifier, index, row)
                if image(backup) != row["before"]:
                    raise ValueError("Retaining changed backup: " + identifier)
                backups.append((backup, row["before"]["kind"]))
        item["expired"] = True
        save(ledger(ctx, identifier), item)
        for backup, kind in backups:
            if kind == "tree":
                shutil.rmtree(backup)
            elif kind == "link" and os.name == "nt":
                os.rmdir(backup)
            else:
                backup.unlink()


def state_lock(ctx):
    return fs.KernelFileLock("run", ctx.state_dir, lock_root=ctx.lock_root)


def execute_external(plan, parent):
    # Native operations have no reversible local file image. Record them separately
    # so a lost receipt cannot invalidate a previously verified file transaction.
    if plan.details["command"] == "rollback":
        return plan.after()
    tx_id = uuid.uuid4().hex
    path = ledger(plan.ctx, tx_id)
    if os.path.lexists(path):
        raise ValueError("External transaction already exists")
    intent = dict(plan.preview(), changes=[], parent=parent)
    record = dict(tx_id=tx_id, phase="external", decision="pending", intent=intent,
                  intent_sha256=digest(intent), created_at=time.time(), post={})
    save(path, record)
    try:
        code, result = plan.after()
        record["receipt"] = result
        if code == 3:
            record["decision"] = "recovery_required"
        elif code and not result.get("changed_any"):
            record["decision"] = "rolled_back"
        else:
            record["decision"] = "verified_committed"
        save(path, record)
        return code, dict(result, external_tx_id=tx_id)
    except Exception as exc:
        record["decision"] = "recovery_required"
        save(path, record)
        raise RecoveryRequired(f"{tx_id}: {exc}") from exc


def run_gated_write(ctx, args, build):
    if not args.apply:
        plan = build()
        preview = plan.preview()
        return 0, dict(preview, status="dry_run_ready", plan_digest=digest(preview))
    if not re.fullmatch("[0-9a-f]{64}", args.expect_plan_digest or ""):
        raise ValueError("Explicit approval and full plan digest required")
    with state_lock(ctx), fs.KernelFileLock("root", Path.home() / ".agents/skills", lock_root=ctx.lock_root):
        plan = build()
        if digest(plan.preview()) != args.expect_plan_digest:
            raise ValueError("Plan drift")
        if any(file_snapshot(ctx.config_dir / k) != v for k, v in plan.inputs.items()):
            raise ValueError("Configuration drift")
        result = dict(status="no_change", changed_any=False)
        try:
            if plan.changes:
                code, result = commit(plan)
                if code:
                    return code, result
            if plan.after:
                code, extra = execute_external(plan, result.get("tx_id"))
                return code, dict(result, **extra)
        except Exception as exc:
            raise RecoveryRequired(str(exc)) from exc
        return 0, result


def fetch_json(ctx, url, hosts):
    path = ctx.state_dir / "http-cache.json"
    try:
        cache = read(path, {})
        entry = cache.get(url, {})
        if digest(entry.get("body_json")) != entry.get("body_sha256"):
            entry = {}
    except (ValueError, AttributeError, TypeError):
        cache, entry = {}, {}
    response = common.http_fetch_url(url, allowed_hosts=hosts, etag=entry.get("etag"))
    if response["status"] == 304 and entry:
        return entry["body_json"]
    if response["status"] != 200:
        raise ValueError(f"HTTP {response['status']}, retry after {response['retry_after']}")
    body = fs.loads_strict_json(response["data"].decode())
    cache[url] = dict(body_json=body, body_sha256=digest(body), etag=response["etag"], cached_at=time.time())
    newest = sorted(cache, key=lambda key: cache[key]["cached_at"])[-200:]
    save(path, {key: cache[key] for key in newest})
    return body
