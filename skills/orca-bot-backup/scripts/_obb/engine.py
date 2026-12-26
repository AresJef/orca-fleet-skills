"""Read-only planning, scheduled verification and serial backup publication."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import datetime
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

import restore_bot as fs
from _obb import config, probe, storage
from _shared import _fleet_common as common, _orca_remote as remote, _rt06 as rt

run = remote.run_orca_routed
digest = common.compute_plan_sha256
ACTIVE_RUN_STATES = ("running", "queued", "pending", "in_progress")


def gate(args, plan):
    sha = digest(plan)
    if args.apply and args.expect_plan_sha != sha:
        raise ValueError("PLAN_CHANGED")
    return dict(plan_sha256=sha, **plan)


def inventory():
    agents = run(["agent", "installed"])
    work = run(["worktree", "list"])
    fs.require(not any(row.get("truncated") or row.get("limited") for row in (agents, work)),
               "INCOMPLETE_INVENTORY")
    providers = [row["id"] for row in agents["agents"]
                 if all(row.get(key, True) is True for key in ("installed", "enabled", "available", "launchable"))]
    workspaces = [row for row in work["worktrees"] if not row.get("isArchived")
                  and not row.get("isBare") and row.get("available", True)]
    return providers, workspaces


def check_orphan_wals(ctx):
    roots = fs.validate_no_link_ancestors(ctx.state_dir / "roots")
    try:
        partitions = list(roots.iterdir())
    except FileNotFoundError:
        return
    for folder in partitions:
        fs.validate_no_link_ancestors(folder)
        fs.require(re.fullmatch("[a-f0-9]{16}", folder.name) and folder.is_dir(),
                   "UNKNOWN_STATE_PARTITION")
        try:
            os.lstat(folder / "pending-commit.json")
        except FileNotFoundError:
            continue
        raise ValueError("PENDING_COMMIT")


def discover(args):
    reason = None
    root_state = None
    mode = "global"
    location = args.config_dir or ""
    try:
        ctx = config.context(args)
        mode, location = ctx.install_mode, ctx.config_location
        fs.validate_no_link_ancestors(location)
        if not os.path.lexists(location):
            config.validate(ctx, config.optional(ctx.config_dir / "overrides.json", {}), True)
            check_orphan_wals(ctx)
            state = "absent"
        else:
            root = Path(config.views(ctx)["effective"]["backupRoot"])
            pending = config.partition(ctx, root) / "pending-commit.json"
            fs.require(not os.path.lexists(pending), "PENDING_COMMIT")
            root_state, _ = storage.inspect(root, config.writer(ctx))
            state = "ready"
    except Exception as error:
        reason = error_code(error)
        state = "blocked"
    survey = common.validate_survey_projection(fs.loads_strict_json(sys.stdin.read())) if args.survey_stdin else {}
    providers, workspaces, available = [], [], False
    try:
        remote.resolve_orca_bin()
        available = True
        providers, workspaces = inventory()
    except Exception:
        pass
    result = common.build_local_only_payload(
        package=config.PACKAGE, install_mode=mode, config_path=location, config_state=state,
        blocked_reason=reason, orca_available=available, current_worktree=os.getenv("ORCA_WORKTREE_ID"),
        installed_providers=providers, existing_workspaces=[row["id"] for row in workspaces])
    if not args.local_only:
        hosts = survey.get("hosts") or remote.discover_hosts()
        result.update(hosts=[{key: row[key] for key in ("id", "kind", "platform", "online", "machineName")
                              if key in row} for row in hosts if row["kind"] in ("local", "environment")],
                      backup_root_state=root_state, source_scan="pending")
    return int(state == "blocked"), result


def setup(ctx, args):
    patch = (fs.loads_strict_json(sys.stdin.read()) if args.patch_stdin else
             fs.read_strict_json(args.answers_file, require_single_link=True))
    views = config.views(ctx, patch)
    root = Path(views["effective"]["backupRoot"])
    old = config.views(ctx)["effective"] if views["original"] else None
    if not old:
        check_orphan_wals(ctx)
    before = config.boundary(ctx, Path(old["backupRoot"])) if old else None
    after = config.boundary(ctx, root)
    changed = common.compute_scope_boundary_changed(before, after)
    for path in {root, Path(old["backupRoot"]) if old else root}:
        fs.require(not os.path.lexists(config.partition(ctx, path) / "pending-commit.json"), "PENDING_COMMIT")
    try:
        state, table = storage.inspect(root, config.writer(ctx))
    except ValueError as error:
        if str(error) != "MISSING_STATUS_TABLE" or args.apply:
            raise
        state, table = "MISSING_STATUS_TABLE", {}
    plan = dict(**views, scope_boundary_changed=changed, previous_boundary=before, boundary=after,
                backup_root_state=state, current_writer=table.get("writer_identity"),
                rebind_required=bool(old and changed))
    result = gate(args, plan)
    if not args.apply:
        return 0, result
    with contextlib.ExitStack() as locks:
        if not old:
            check_orphan_wals(ctx)
        if old and changed:
            try:
                locks.enter_context(fs.KernelFileLock("run", Path(old["backupRoot"])))
            except (OSError, fs.LockOrderError) as error:
                raise ValueError("OLD_ROOT_BUSY") from error
            previous = config.partition(ctx, Path(old["backupRoot"]))
            fs.require(not os.path.lexists(previous / "pending-commit.json"), "PENDING_COMMIT")
            prior_run = config.optional(previous / "last-run.json", {}).get("last_run")
            fs.require(not prior_run or prior_run.get("finished_at"), "OLD_ROOT_BUSY")
            for item in rt.inspect_schedules(run):
                decoded = item["decoded"]
                if decoded and decoded["script_path"] == str(config.SCRIPT):
                    row = item["automation"]
                    fs.require(row["enabled"] is False, "STOP_OLD_SCHEDULE_FIRST")
                    require_idle(row["id"])
        fs.require(digest(config.views(ctx, patch)) == digest(views), "PLAN_CHANGED")
        current_state, current_table = storage.inspect(root, config.writer(ctx))
        fs.require(current_state == state and current_table["writer_identity"] == table["writer_identity"],
                   "PLAN_CHANGED")
        config.persist_writer(ctx, after["writer_identity"])
        fs.ensure_private_dir(ctx.config_dir)
        fs.atomic_write_json(ctx.config_location, views["base_config"])
        actual = config.views(ctx)
        for key in ("base_config", "overrides", "effective"):
            fs.require(digest(actual[key]) == digest(views[key]), "CONFIG_READBACK_FAILED")
        result["status"] = "verified_committed"
    return 0, result


def schedule_target(ctx, args):
    target = {key: getattr(args, key) for key in ("bot", "bot_id", "provider", "workspace",
                                                  "project", "repo", "host")}
    for value in target.values():
        fs.require(value is None or value.strip() and not value.startswith("-"), "INVALID_TARGET")
    fields = {}
    if ctx.self_bot_id:
        matches = [row for row in remote.list_host_bots() if row["name"] == args.bot]
        fs.require(len(matches) == 1 and args.bot_id in (None, ctx.self_bot_id)
                   and matches[0]["id"] == ctx.self_bot_id, "BOT_IDENTITY_MISMATCH")
        target["bot_id"] = ctx.self_bot_id
    else:
        providers, workspaces = inventory()
        fs.require(providers.count(args.provider) == 1, "PROVIDER_UNAVAILABLE")
        if args.project and not args.host:
            hosts = {row.get("hostId") for row in workspaces
                     if row.get("projectId") == args.project.removeprefix("id:")}
            fs.require(len(hosts) <= 1, "AMBIGUOUS_TARGET")
        matches = []
        for row in workspaces:
            identity = row.get("identity")
            alias = identity.get("key") if isinstance(identity, dict) else identity
            if (row.get("hostId") != (args.host or "local") or not row.get("id")
                    or args.workspace and args.workspace.removeprefix("id:") not in (row["id"], alias)
                    or args.repo and args.repo.removeprefix("id:") != row.get("repoId")
                    or args.project and args.project.removeprefix("id:") != row.get("projectId")):
                continue
            matches.append(row)
        if args.workspace:
            fs.require(len(matches) == 1, "AMBIGUOUS_TARGET")
            target["workspace"] = "id:" + matches[0]["id"]
        else:
            setups = {(row.get("projectId"), row.get("projectHostSetupId"), row.get("repoId"))
                      for row in matches}
            fs.require(len(setups) == 1, "AMBIGUOUS_TARGET")
            project, setup, repo = setups.pop()
            fs.require(project and setup and repo, "UNVERIFIED_TARGET")
            fields = dict(projectId=project, executionTargetId=setup)
    _, expected = rt._target(ctx.install_mode, **target, target_fields=fields)
    return target, fields, expected


def wrapper(ctx, root, args):
    boundary = config.boundary(ctx, root)
    scope = rt.compute_scope_sha(**boundary)
    binding = str(uuid.uuid5(uuid.NAMESPACE_URL, scope + ("/catchup" if args.catchup_only else "/main")))
    flags = ["--config-dir", str(ctx.config_dir), "--state-dir", str(ctx.state_dir)]
    if args.catchup_only:
        flags.append("--catchup-only")
    spec = rt.PackageScheduleSpec("backup", *args.budgets, 5, 280, 300)
    command = rt.build_rt06_wrapper(python_exe=boundary["canonical_python"], script_path=config.SCRIPT,
                                    subcmd=spec.subcmd, expected_mode=ctx.install_mode, binding_id=binding,
                                    scope_sha=scope, outer_hard_limit=spec.outer_hard_limit, extra_flags=flags)
    return spec, command, binding, scope


def matching(command, name=None):
    wanted = rt.decode_rt06_wrapper(command)
    matches = []
    for item in rt.inspect_schedules(run):
        row, decoded = item["automation"], item["decoded"]
        if decoded and (decoded["binding_id"] == wanted["binding_id"] or
                        decoded["script_path"] == wanted["script_path"] and
                        ("--catchup-only" in decoded["extra_flags"]) == ("--catchup-only" in wanted["extra_flags"])):
            if (decoded["scope_sha"] != wanted["scope_sha"] and row["enabled"] is False
                    and decoded["binding_id"] != wanted["binding_id"]):
                continue
            fs.require(decoded == wanted, "SCHEDULE_DRIFT")
            matches.append(row)
        elif (name and row.get("name") == name) or (not decoded and row.get("precheck") and
                                         "Orca Bot Backup" in row.get("name", "")):
            raise ValueError("UNKNOWN_SCHEDULE_OWNER")
    fs.require(len(matches) <= 1, "DUPLICATE_SCHEDULE")
    return matches[0] if matches else None


def resume(row):
    identifier = row["id"]
    def show():
        return run(["automations", "show", identifier])["automation"]
    def owned(current):
        return (current["precheck"]["command"] == row["precheck"]["command"]
                and all(current.get(key) == row.get(key) for key in (
                    "id", "bot", "agentId", "workspaceMode", "workspaceId", "projectId",
                    "executionTargetId", "executionTargetType")))

    def same(current):
        return owned(current) and all(current.get(key) == row.get(key) for key in (
            "name", "precheck", "rrule", "timezone", "prompt"))

    before = show()
    fs.require(same(before) and before["enabled"] is False, "SCHEDULE_DRIFT")
    try:
        run(["automations", "edit", identifier, "--enabled"])
        current = show()
        if same(current) and current["enabled"] is True:
            return dict(id=identifier, status="enabled_verified")
    except Exception:
        pass
    try:
        current = show()
        if owned(current):
            try:
                run(["automations", "edit", identifier, "--disabled"])
            except Exception:
                # An edit can succeed even if the response is lost.
                pass
            current = show()
            if owned(current) and current["enabled"] is False:
                return dict(id=identifier, status="disabled_reverted")
    except Exception:
        pass
    return dict(id=identifier, status="outcome_unknown")


def schedule(ctx, args, root, settings):
    spec, command, binding, scope = wrapper(ctx, root, args)
    target, fields, expected = schedule_target(ctx, args)
    label = "Catchup" if args.catchup_only else "Daily"
    hour = 18 if args.catchup_only else 6
    name = args.name or "Orca Bot Backup " + label
    row = matching(command, name)
    pin = config.partition(ctx, root) / ("schedule-" + binding + ".json")
    previous = config.optional(pin)
    if previous:
        fs.require(row and (previous["id"] is None or previous["id"] == row["id"]),
                   "SCHEDULE_RECONCILIATION_REQUIRED")
    options = dict(command=command, name=name, prompt="Review the Orca Bot Backup status and report alerts.",
                   rrule=args.rrule or f"FREQ=DAILY;BYHOUR={hour};BYMINUTE=0",
                   timezone=args.timezone or common.default_iana_timezone(), enable_after_verify=args.enable_after_verify,
                   target_fields=fields, **target)
    if row:
        checks = dict(precheck=dict(command=command, timeoutSeconds=spec.precheck_timeout),
                      **expected, **{key: options[key] for key in ("prompt", "rrule", "timezone")})
        fs.require(type(row["enabled"]) is bool and all(row.get(k) == v for k, v in checks.items())
                   and (ctx.self_bot_id or not row.get("bot")), "SCHEDULE_DRIFT")
    state, _ = storage.inspect(root, config.writer(ctx))
    fs.require(state != "foreign", "WRITER_CONFLICT")
    plan = dict(options=options, scope_sha=scope, binding_id=binding, settings=settings,
                writer_identity=config.writer(ctx), existing_id=row["id"] if row else None,
                enabled=row["enabled"] if row else False, backup_root_state=state)
    result = gate(args, plan)
    if args.apply:
        fs.require(digest(config.views(ctx)["effective"]) == digest(settings), "PLAN_CHANGED")
        fs.require(matching(command, name) == row, "SCHEDULE_DRIFT")
        config.persist_writer(ctx, config.writer(ctx))
        fs.ensure_private_dir(pin.parent)
        if not row:
            # A disconnected create must be reconciled by inventory before a retry.
            fs.atomic_write_json(pin, dict(id=None, binding_id=binding))
            receipt = rt.create_and_verify_schedule(run, spec=spec, **options)
        elif row["enabled"] or not args.enable_after_verify:
            receipt = dict(id=row["id"], status="enabled_verified" if row["enabled"] else "disabled_verified")
        else:
            receipt = resume(row)
        result["receipt"] = receipt
        if receipt.get("id"):
            fs.atomic_write_json(pin, dict(id=receipt["id"], binding_id=binding, expected=expected))
        if receipt["status"] not in ("enabled_verified", "disabled_verified"):
            return 1, result
    return 0, result


class SessionLog(remote.RemoteSessionTracker):
    def __init__(self, path):
        super().__init__()
        self.path = path

    def persist(self):
        if self.path:
            with self._lock:
                if self._handles:
                    fs.ensure_private_dir(self.path.parent)
                    fs.atomic_write_json(self.path, sorted(self._handles))
                else:
                    self.path.unlink(missing_ok=True)

    def create(self, host_id, **kwargs):
        handle = super().create(host_id, **kwargs)
        self.persist()
        return handle

    def close(self, host_id, handle):
        result = super().close(host_id, handle)
        self.persist()
        return result


def error_code(error):
    if isinstance(error, (fs.BotPendingIntentError, probe.BotPendingIntentError)):
        return error.code
    if isinstance(error, BlockingIOError):
        return "BOT_LOCK_BUSY"
    return str(error) if re.fullmatch("[A-Z_]+", str(error)) else type(error).__name__


def automation_metadata(host):
    def routed(argv, **_):
        return run(argv, environment=host)
    by_bot = {}
    for item in rt.inspect_schedules(routed):
        row = item["automation"]
        bot = row.get("bot") or {}
        if not bot.get("botId"):
            continue
        record = {key: row.get(key) for key in ("name", "prompt", "rrule", "timezone")}
        record.update(runsIn=bot.get("runsIn"), resultsTo=bot.get("resultsTo"),
                      needs_review=bool(row.get("precheck")))
        by_bot.setdefault(bot["botId"], []).append(record)
    return by_bot


def collect_host(host, bots, settings, table, root, write, tracker):
    key = host["id"]
    local = host["kind"] == "local"
    manager = contextlib.nullcontext() if local else remote.RemoteHostSession(
        key, host["platform"], tracker=tracker)
    alerts = []
    batch = {}
    automations = automation_metadata(key)
    with manager as session:
        if session:
            session.upload("MEM", Path(probe.__file__).read_bytes())
        for bot in bots:
            slug = bot["slug"]
            try:
                previous = table["bots"].get(slug, {}).get("bundle", {})
                fs.check_mirror_conflicts(root / "latest" / slug, previous.get("files", {}))
                schedules = automations.get(bot["id"], [])
                options = dict(bot_id=bot["id"], name=bot["name"], schedules=schedules,
                               allowlist=settings["binaryAllowlist"], write=write)
                if local:
                    manifest, frozen = probe.freeze(**options)
                else:
                    reply = session.request("manifest", options=options)
                    if reply.get("error"):
                        raise ValueError(reply["error"])
                    manifest = reply["files"]
                    schedules = reply["schedules"]
                fs.plan_restore_paths(manifest)
                if manifest != previous.get("files"):
                    fs.check_mirror_conflicts(root / "latest" / slug, manifest)
                tools = run(["bot", "tools", "--bot", bot["name"]], environment=key)
                schedules = sorted(schedules, key=digest)
                probe.scan_bytes("tools.json", json.dumps([tools, schedules], ensure_ascii=False).encode())
                bundle = dict(schemaVersion=2, bot_id=bot["id"], host_id=key,
                              files=manifest, tools=tools, automations=schedules)
                fs.validate_bundle(bundle)
                files = {}
                for name, meta in manifest.items():
                    cached = root / "latest" / slug / name
                    data = None
                    if previous.get("bot_id") == bot["id"] and previous["files"].get(name) == meta:
                        if fs.fingerprint(cached) == fs.expected(meta):
                            data = cached.read_bytes()
                        elif previous == bundle:
                            snap = table["bots"][slug]["snapshots"][0]
                            archive = storage.verified(root, snap)
                            restored, contents = fs.read_archive(archive)
                            fs.require(restored == bundle, "ARCHIVE_BUNDLE_CHANGED")
                            files.update(contents)
                            break
                    if data is None:
                        if local:
                            data = frozen[name]
                        else:
                            chunks = []
                            for offset in range(0, meta["size"], 16 * 1024 * 1024):
                                request = dict(op="read", path=name, offset=offset)
                                chunks.append(session.call(json.dumps(request).encode()))
                            data = b"".join(chunks)
                    fs.verify_data(data, meta)
                    files[name] = data
                for name, data in files.items():
                    probe.scan_bytes(name, data, options["allowlist"])
                batch[slug] = bundle, files
            except Exception as error:
                alert = dict(code=error_code(error), slug=slug)
                if isinstance(error, (fs.BotPendingIntentError, probe.BotPendingIntentError)):
                    alert["recovery"] = str(error)
                alerts.append(alert)
    return batch, alerts


def host_plan(args, settings, table, alerts):
    hosts = {row["id"]: row for row in remote.discover_hosts()}
    selected = sorted(set(args.hosts or settings["hosts"]))
    fs.require(set(selected) <= set(settings["hosts"]), "HOST_OUT_OF_SCOPE")
    claims = {}
    for pair in args.claim_slug:
        slug, bot_id = pair.split("=", 1)
        storage.slug_ok(slug)
        fs.require(slug not in claims and bot_id not in claims.values(), "SLUG_CONFLICT")
        claims[slug] = bot_id
    today = datetime.date.today().isoformat()
    coverage = table["hosts"].copy()
    work = {}
    used = set()
    for key in selected:
        host = hosts.get(key)
        old = coverage.get(key, {})
        if not host:
            alerts.append(dict(code="HOST_NOT_FOUND", host=key))
            coverage.pop(key, None)
            continue
        if (args.catchup_only and not claims and not args.claim_writer
                and old.get("date") == today and old.get("ok") is True):
            continue
        if host.get("online") is False or host.get("status") == "offline":
            since = old.get("last_ok", old.get("offline_since", time.time()))
            coverage[key] = dict(ok=False, offline_since=since)
            if time.time() - since >= settings["offlineGraceHours"] * 3600:
                alerts.append(dict(code="OFFLINE_GRACE_EXCEEDED", host=key))
            continue
        try:
            bots = remote.list_host_bots(key)
            fs.require(bots, "NO_REGISTERED_BOTS")
        except Exception as error:
            alerts.append(dict(code=error_code(error), host=key))
            coverage.pop(key, None)
            continue
        rows = []
        for bot in bots:
            bot_id, name = bot["id"], bot["name"]
            if (not name or name.startswith("-") or probe.sensitive(name) or probe.sensitive(bot_id)
                    or sum(row["id"] == bot_id or row["name"] == name for row in bots) != 1):
                alerts.append(dict(code="BOT_IDENTITY_MISMATCH", host=key))
                continue
            prior = [slug for slug, record in table["bots"].items()
                     if record["bundle"]["bot_id"] == bot_id and record["bundle"]["host_id"] == key]
            slug = next((s for s, value in claims.items() if value == bot_id), None)
            if not slug:
                slug = prior[0] if prior else re.sub("[^a-z0-9]+", "-", name.lower()).strip("-")[:60]
                slug = slug or "bot-" + digest([key, bot_id])[:12]
            storage.slug_ok(slug)
            fs.require(slug not in used and (slug not in table["bots"] or slug in prior
                       or claims.get(slug) == bot_id), "SLUG_CONFLICT")
            used.add(slug)
            rows.append(dict(slug=slug, id=bot_id, name=name))
        work[key] = host, sorted(rows, key=lambda row: row["slug"])
    fs.require(set(claims) <= used, "SLUG_CONFLICT")
    return selected, claims, coverage, work


def runs_page(identifier, cursor, error):
    argv = ["automations", "runs", "--id", identifier, "--limit", "20"]
    if cursor:
        argv.extend(["--cursor", cursor])
    page = run(argv)
    rows = page.get("runs")
    token = page.get("nextCursor")
    fs.require(isinstance(rows, list) and len(rows) <= 20 and not page.get("truncated")
               and all(isinstance(row, dict) and row.get("automationId", identifier) == identifier
                       for row in rows)
               and (token is None or isinstance(token, str) and token.strip()), error)
    return rows, token


def require_idle(identifier):
    cursor = None
    seen = set()
    settled = ("completed", "skipped_precheck", "failed", "error", "timeout", "cancelled", "canceled")
    for _ in range(100):
        rows, cursor = runs_page(identifier, cursor, "OLD_ROOT_BUSY")
        fs.require(all(row.get("status") in settled for row in rows), "OLD_ROOT_BUSY")
        if not cursor:
            return
        fs.require(cursor not in seen, "OLD_ROOT_BUSY")
        seen.add(cursor)
    raise ValueError("OLD_ROOT_BUSY")


def verified_run(row, receipts):
    # The wrapper maps verified suppression to exit 1 and wakes the agent on 0.
    result = row.get("precheckResult")
    if (not isinstance(result, dict) or type(result.get("exitCode")) is not int
            or result.get("timedOut") is not False or result.get("error")):
        return False
    # Orca records milliseconds, while the local ledger stores seconds.
    started, ended = result.get("startedAt"), result.get("completedAt")
    if type(started) not in (int, float) or type(ended) not in (int, float):
        return False
    matching = [receipt for receipt in receipts if started <= receipt["finished_at"] * 1000 <= ended]
    if len(matching) != 1:
        return False
    if matching[0]["ok"] is True:
        return row.get("status") == "skipped_precheck" and result["exitCode"] == 1
    # An already reported failure must not trigger another wake indefinitely.
    return (matching[0]["ok"] is False and row.get("status") == "completed"
            and result["exitCode"] == 0)


def reconcile(identifier, ledger, alerts):
    receipts = ledger["recent_receipts"].get(identifier, [])
    cursors = ledger["reconcile_cursors"]
    cursor = cursors.get(identifier)
    token = newest = None
    count = 0
    for _ in range(10):
        rows, token = runs_page(identifier, token, "INCOMPLETE_RUNS")
        for row in rows:
            count += 1
            if row["id"] == cursor:
                if newest:
                    cursors[identifier] = newest
                return
            if row.get("status") in ACTIVE_RUN_STATES:
                # Descending history: only rows older than the oldest open run
                # belong to a contiguous settled interval above the cursor.
                newest = None
                continue
            newest = newest or row["id"]
            if not verified_run(row, receipts):
                alerts.append(dict(code="UNVERIFIED_SCHEDULED_RUN", automation_id=identifier))
        if not token or count >= 200:
            break
    if cursor or token:
        alerts.append(dict(code="RECONCILE_CURSOR_EVICTED", automation_id=identifier))
    if newest:
        cursors[identifier] = newest


def verify_binding(ctx, root, args):
    spec, command, binding, scope = wrapper(ctx, root, args)
    fs.require((args.binding_id, args.expect_scope_sha, args.expected_mode) ==
               (binding, scope, ctx.install_mode), "BINDING_MISMATCH")
    row = matching(command)
    fs.require(row and row["enabled"] is True and row["precheck"]["timeoutSeconds"] == spec.precheck_timeout,
               "UNVERIFIED_SCHEDULE")
    pin = config.optional(config.partition(ctx, root) / ("schedule-" + binding + ".json"))
    if pin:
        fs.require(pin["id"] == row["id"] and all(row.get(k) == v for k, v in pin["expected"].items()),
                   "SCHEDULE_DRIFT")
    if ctx.self_bot_id:
        fs.require(row["bot"]["botId"] == ctx.self_bot_id, "WRONG_BOT")
    else:
        fs.require(not row.get("bot") and row.get("agentId") and row.get("executionTargetId"),
                   "WRONG_TARGET")
    return row["id"]


def backup(ctx, args, root, settings):
    scheduled = args.command == "precheck"
    if scheduled:
        args.claim_writer, args.claim_slug, args.hosts, args.apply = False, [], None, True
        verify_binding(ctx, root, args)
    writer = config.writer(ctx)
    state = config.partition(ctx, root)
    wal = state / "pending-commit.json"
    last = state / "last-run.json"
    run_id = args.run_id if scheduled else uuid.uuid4().hex
    run_lock = fs.KernelFileLock("run", root) if args.apply else contextlib.nullcontext()
    def root_lock():
        return fs.KernelFileLock("root", root) if args.apply else contextlib.nullcontext()
    alerts = []
    with run_lock:
        fs.require(digest(config.views(ctx)["effective"]) == digest(settings), "PLAN_CHANGED")
        identifier = verify_binding(ctx, root, args) if scheduled else None
        ledger = config.optional(last, dict(recent_receipts={}, reconcile_cursors={}, clocks={}))
        if scheduled:
            reconcile(identifier, ledger, alerts)
            clock = ledger["clocks"].get("last_scheduled_ok_at")
            if clock and time.time() - clock > 26 * 3600:
                alerts.append(dict(code="SCHEDULE_GAP"))
        with root_lock():
            pending = config.optional(wal)
            fs.require(pending is None or pending.get("root") == str(root) and
                       pending.get("writer_identity") == writer, "WAL_MISMATCH")
            condition, table = storage.inspect(root, writer, pending)
            fs.require(condition != "foreign" or args.claim_writer, "WRITER_CONFLICT")
        prior = ledger.get("last_run", {})
        debt = set(ledger.get("incomplete_hosts", []))
        if not (prior.get("finished_at") and prior.get("ok") is True
                and prior.get("verified_clean") is True and prior.get("alerts") == []):
            debt.update(prior.get("hosts") or settings["hosts"])
        if pending:
            debt.update(settings["hosts"])
        planning = dict(table, hosts=table["hosts"].copy())
        for host in debt.intersection(planning["hosts"]):
            planning["hosts"][host] = dict(planning["hosts"][host], ok=False)
        selected, claims, coverage, work = host_plan(args, settings, planning, alerts)
        authorization = dict(boundary=config.boundary(ctx, root), settings=settings, hosts=selected,
                             bots={key: rows for key, (_, rows) in work.items()},
                             claim_writer=args.claim_writer, claim_slugs=claims, catchup_only=args.catchup_only,
                             current_writer=table["writer_identity"] if condition != "empty" else None,
                             pending_sha=digest(pending))
        result = gate(args, authorization) if not scheduled else {}
        if args.apply:
            config.persist_writer(ctx, writer)
            fs.ensure_private_dir(state)
            ledger["incomplete_hosts"] = sorted(debt | set(selected))
            ledger["last_run"] = dict(run_id=run_id, hosts=selected, started_at=time.time(), finished_at=None,
                                      ok=False, alerts=[], verified_clean=False, automation_id=identifier)
            fs.atomic_write_json(last, ledger)
            if scheduled:
                record = dict(run_id=run_id, last_run_path=str(last))
                for directory in (ctx.state_dir, state):
                    runs = fs.ensure_private_dir(directory / "precheck-runs")
                    fs.atomic_write_json(runs / (run_id + ".json"), record)
            if pending:
                with root_lock():
                    table = storage.replay(root, wal, writer, alerts)
                    if wal.exists():
                        raise ValueError(alerts[-1]["code"] if alerts else "PENDING_COMMIT")
                    coverage = table["hosts"].copy()
        shortcut = (args.catchup_only and not work and not pending and not alerts and not args.claim_writer
                    and all(coverage.get(key, {}).get("ok") is True for key in selected))
        tracker = SessionLog(state / "active-sessions" / (run_id + ".json") if scheduled else None)
        batch = {}
        def collect(key):
            host, rows = work[key]
            try:
                return collect_host(host, rows, settings, table, root, args.apply, tracker)
            except Exception as error:
                return {}, [dict(code=error_code(error), host=key)]
        try:
            if len(work) > 1:
                with ThreadPoolExecutor(max_workers=settings["maxConcurrentHosts"]) as pool:
                    results = list(pool.map(collect, work))
            else:
                results = [collect(key) for key in work]
            for key, (collected, failures) in zip(work, results):
                batch.update(collected)
                alerts.extend(failures)
                if failures or any(alert.get("host") == key for alert in alerts):
                    coverage.pop(key, None)
                else:
                    coverage[key] = dict(ok=True, date=datetime.date.today().isoformat(), last_ok=time.time())
        finally:
            clean = tracker.close_all()["verified_clean"]
        if not clean:
            alerts.append(dict(code="REMOTE_CLEANUP_UNVERIFIED"))
        if args.apply and not shortcut:
            fs.require(digest(config.views(ctx)["effective"]) == digest(settings), "PLAN_CHANGED")
            with root_lock():
                _, current = storage.inspect(root, writer)
                fs.require(digest(current) == digest(table), "STATUS_CHANGED")
                storage.commit(root, wal, writer, table, batch, coverage, settings["retention"], alerts)
        result.update(alerts=alerts, verified_clean=clean, collected=sorted(batch), shortcut=shortcut)
        if args.apply:
            now = time.time()
            receipt = dict(run_id=run_id, started_at=ledger["last_run"]["started_at"], finished_at=now, ok=not alerts and clean, alerts=alerts,
                           verified_clean=clean, automation_id=identifier)
            receipt["hosts"] = selected
            if receipt["ok"]:
                ledger["incomplete_hosts"] = sorted(debt - set(selected))
            ledger["last_run"] = receipt
            if scheduled:
                recent = ledger["recent_receipts"].setdefault(identifier, [])
                recent.append(dict(run_id=run_id, finished_at=now, ok=receipt["ok"]))
                del recent[:-32]
                if receipt["ok"] or all(a["code"] == "SCHEDULE_GAP" for a in alerts):
                    ledger["clocks"]["last_scheduled_ok_at"] = now
            if (receipt["ok"] and not shortcut and set(selected) == set(settings["hosts"])
                    and all(coverage.get(key, {}).get("ok") is True for key in settings["hosts"])):
                ledger["clocks"]["last_full_coverage_ok_at"] = now
            fs.atomic_write_json(last, ledger)
        if alerts:
            return 10, result
        return (42 if scheduled or shortcut else 0), result


def main(args):
    if args.command == "discover":
        return discover(args)
    ctx = config.context(args)
    if args.command == "setup-apply":
        return setup(ctx, args)
    settings = config.views(ctx)["effective"]
    root = Path(settings["backupRoot"])
    if args.command == "status":
        state = config.partition(ctx, root)
        pending = config.optional(state / "pending-commit.json")
        condition, table = storage.inspect(root, config.writer(ctx), pending)
        ledger = config.optional(state / "last-run.json")
        in_flight = bool(ledger and not ledger["last_run"].get("finished_at"))
        return 0, dict(last_run=ledger, in_flight=in_flight, pending_commit=pending,
                       status=table if condition != "empty" else None, backup_root_state=condition)
    if args.command == "schedule":
        fs.require(not os.path.lexists(config.partition(ctx, root) / "pending-commit.json"), "PENDING_COMMIT")
        return schedule(ctx, args, root, settings)
    return backup(ctx, args, root, settings)
