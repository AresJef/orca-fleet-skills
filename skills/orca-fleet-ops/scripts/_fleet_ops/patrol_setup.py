"""Inventory, reporting, configuration and verified local schedules."""
import io
import os
from pathlib import Path
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import zipfile

from _shared import _fleet_common as common, _fleet_fs as fs, _orca_remote as remote, _rt06
from _fleet_ops import baseline_ops, skills_ops, state_tx as tx

TOOL_REGISTRY = {"codex": "@openai/codex", "claude": "@anthropic-ai/claude-code",
                 "gemini": "@google/gemini-cli"}
CAPABILITIES = {"skills": "write", "safety_baseline": "write",
                "ai_cli": "read", "orca_settings": "read"}
SPEC = _rt06.PackageScheduleSpec(package="ops", work_soft_limit=45, self_cleanup=5,
                                 supervisor_cleanup_sec=0, margin=5, outer_hard_limit=60,
                                 precheck_timeout=75)
SCRIPTS = Path(__file__).parents[1]


def catalog(name):
    filename = name + ".json"
    if hasattr(__loader__, "archive"):
        with zipfile.ZipFile(__loader__.archive) as archive:
            return fs.loads_strict_json(archive.read("defaults/" + filename).decode())
    return fs.read_strict_json(SCRIPTS.parent / "assets/defaults" / filename, require_single_link=True)


def package_bytes():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(SCRIPTS / "fleet_ops.py", "__main__.py")
        for folder in ("_shared", "_fleet_ops"):
            for path in (SCRIPTS / folder).glob("*.py"):
                fs.ensure_single_hardlink(path)
                archive.write(path, path.relative_to(SCRIPTS).as_posix())
        for path in (SCRIPTS.parent / "assets/defaults").glob("*.json"):
            fs.ensure_single_hardlink(path)
            archive.write(path, "defaults/" + path.name)
    return data.getvalue()


def validate_catalogs(config):
    safety = catalog("safety-baseline.catalog")
    settings = catalog("orca-settings.catalog")
    if (set(config["safetyBaseline"]) - safety.keys() or set(config["orcaSettings"]) - settings["optional"].keys()
            or config["aiCliStates"].keys() - TOOL_REGISTRY.keys()):
        raise ValueError("Unknown catalog entry")
    if config.get("baselineValues", {}).keys() - safety.keys():
        raise ValueError("Unknown baseline tool")
    for key in ("plugins", "skills"):
        if key not in config:
            raise ValueError("Missing " + key)
    if "migration" not in config:
        raise ValueError("Missing migration")


def local_only(ctx, error=None):
    try:
        if error:
            raise error
        base, _, config = tx.configuration(ctx)
        if base is not None:
            validate_catalogs(config)
        state, reason = ("ready" if base is not None else "absent"), None
    except Exception as exc:
        state, reason = "blocked", str(exc) or type(exc).__name__
    try:
        remote.resolve_orca_bin()
        available = True
    except OSError:
        available = False
    workspaces = []
    if available:
        try:
            rows = remote.run_orca_routed(["worktree", "list"], timeout=5)["worktrees"]
            workspaces = [r["id"] for r in rows if r.get("hostId") == "local" and r.get("id")]
        except Exception:
            pass
    return common.build_local_only_payload(
        package=tx.PACKAGE, install_mode=ctx.install_mode, config_path=ctx.config_location,
        config_state=state, blocked_reason=reason, orca_available=available,
        current_worktree=os.getenv("ORCA_WORKTREE_ID"), existing_workspaces=workspaces,
        installed_providers=[name for name in TOOL_REGISTRY if shutil.which(name)])


def db_path():
    if os.name == "nt":
        base = Path(os.environ["APPDATA"])
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    return tx.public_path(base / "orca/profile-state.db")


def settings(keys):
    path = fs.canonical_no_link_path(db_path())
    fs.ensure_single_hardlink(path)
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA busy_timeout = 2000")

        def active():
            rows = db.execute("SELECT id FROM profiles WHERE active=1").fetchall()
            if len(rows) != 1:
                raise ValueError("Unknown active profile")
            return rows[0][0]

        profile = active()
        values = {}
        for key in keys:
            row = db.execute("SELECT value FROM settings WHERE profile_id=? AND key=?",
                             (profile, key)).fetchall()
            if len(row) != 1:
                raise ValueError("Unreadable setting: " + key)
            value = row[0][0]
            values[key] = fs.loads_strict_json(value) if isinstance(value, str) else value
        if profile != active():
            raise ValueError("Active profile changed")
        return values
    finally:
        db.close()


def cli_versions(config):
    versions = {}
    for name in TOOL_REGISTRY:
        state = config["aiCliStates"].get(name, "active")
        if state == "disabled":
            continue
        binary = shutil.which(name)
        if not binary:
            continue
        if state == "paused":
            versions[name] = "paused"
            continue
        proc = subprocess.run([binary, "--version"], capture_output=True, timeout=8, check=True,
                              stdin=subprocess.DEVNULL, encoding="utf-8")
        versions[name] = re.search(r"\d+\.\d+\.\d+(?:-[\w.-]+)?", proc.stdout)[0]
    return versions


def collect(config, scan=False, multi=False):
    if scan:
        return dict(tools={k: shutil.which(k) for k in TOOL_REGISTRY}, skills=skills_ops.inventory(),
                    profile_database=str(db_path()),
                    bundled=[row["name"] for row in skills_ops.installed()],
                    plugins=[row["key"] for row in skills_ops.plugins()])
    facts = {}
    enabled = config["modules"]
    if enabled["ai_cli"]:
        facts["ai_cli"] = cli_versions(config)
    if enabled["skills"]:
        facts["skills"] = skills_ops.inventory()
        facts["plugins"] = {item["key"]: item.get("version") for item in skills_ops.plugins()}
        facts["sources"] = {}
        for item in skills_ops.installed():
            if not item.get("sourceId") or not item.get("sourceKind"):
                raise ValueError("Missing installed source fields")
            facts["sources"][item["name"]] = [item["sourceKind"], item["sourceId"], item.get("version")]
    if enabled["safety_baseline"]:
        facts["safety_baseline"] = baseline_ops.inspect_baselines(config, catalog("safety-baseline.catalog"))
    if enabled["orca_settings"]:
        keys = list(catalog("orca-settings.catalog")["required"])
        facts["orca_settings"] = settings(keys + (config["orcaSettings"] if multi else []))
    return facts


def run_jobs(jobs, deadline):
    results = queue.Queue()

    def worker(key, job):
        try:
            results.put((key, job(), None))
        except Exception as exc:
            results.put((key, None, str(exc) or type(exc).__name__))

    for key, job in jobs.items():
        threading.Thread(target=worker, args=(key, job), daemon=True).start()
    output, gaps = {}, {}
    while len(output) + len(gaps) < len(jobs):
        try:
            key, value, error = results.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            break
        if error:
            gaps[key] = error
        else:
            output[key] = value
    for key in jobs.keys() - output.keys() - gaps.keys():
        gaps[key] = "timeout"
    return output, gaps


def selected(config):
    hosts = config["hosts"]
    return [key for key in hosts["selected"] if key not in hosts["exclude"]]


def routes(config, survey=None):
    rows = survey["hosts"] if survey else remote.discover_hosts()
    hosts = {r["id"]: r for r in rows}
    ids = selected(config)
    if survey and survey.get("selected_hosts"):
        ids = [item["id"] if isinstance(item, dict) else item for item in survey["selected_hosts"]]
    gaps = {}
    for key in ids:
        host = hosts.get(key)
        if (not host or host.get("online") is False or host.get("status") == "offline"
                or (survey and key in survey.get("unreachable_hosts", []))
                or host.get("needs_verification") or host.get("platform") not in ("darwin", "linux", "windows", "win32")
                or (key == "local") != (host["kind"] == "local")):
            gaps[key] = "missing, offline or unverified host"
    if not ids or len(set(ids)) != len(ids):
        raise ValueError("No selected hosts")
    return hosts, ids, gaps


def dispatch(host, payload, request, timeout=60):
    output = remote.run_memory_zip_dispatch(host["id"], host["platform"], payload, args=("batch",),
                                            stdin=common.canonical_json_bytes(request), timeout=timeout)
    response = fs.loads_strict_json(output.decode())
    if response.get("target_host") != host["id"]:
        raise ValueError("Unexpected remote identity")
    return response


def survey_fleet(ctx, config, scan=False, survey=None, precheck=False):
    deadline = time.monotonic() + (45 if precheck else 90)
    try:
        hosts, ids, gaps = routes(config, survey)
    except Exception as exc:
        hosts, ids = {}, selected(config)
        gaps = {key: "Discovery failed: " + str(exc) for key in ids}
    jobs = {}
    payload = None
    request = dict(op="collect", scope=ids, config={k: config[k] for k in ("modules", "aiCliStates", "safetyBaseline",
                   "orcaSettings")}, scan=scan, multi=len(ids) > 1)
    request["config"]["baselineValues"] = config.get("baselineValues", {})
    for key in ids:
        if key in gaps:
            continue
        if key == "local":
            jobs[key] = lambda: collect(config, scan, len(ids) > 1)
        else:
            if payload is None:
                payload = package_bytes()
            jobs[key] = lambda host=hosts[key]: dispatch(
                host, payload, dict(request, target_host=host["id"]), max(1, deadline-time.monotonic()))
    facts, failed = run_jobs(jobs, deadline)
    gaps.update(failed)
    topology = "single" if ids == ["local"] else "fleet"
    result = dict(topology_mode="incomplete" if gaps else topology, selected_hosts=ids,
                  facts=facts, gaps=gaps, target_count=len(ids), sampled_count=len(facts))
    if scan:
        fields = ("id", "kind", "platform", "online", "status", "needs_verification")
        local = local_only(ctx)
        projection = dict(schema_version=1, selected_hosts=ids, unreachable_hosts=list(gaps),
                          **{key: local[key] for key in ("os_platform", "host_timezone", "current_worktree",
                                                         "existing_workspaces", "installed_providers")},
                          install_mode=ctx.install_mode, surveyed_at=time.time(),
                          hosts=[{k: h[k] for k in fields if k in h} for h in hosts.values()])
        result["survey_projection"] = common.validate_survey_projection(projection)
    else:
        analyze(ctx, config, result, deadline)
    return result


def analyze(ctx, config, report, deadline):
    facts, gaps = report["facts"], report["gaps"]
    findings, unknown, compare = [], [], {}
    tools = {tool for row in facts.values() for tool, v in row.get("ai_cli", {}).items() if v != "paused"}
    jobs = {tool: lambda name=tool: tx.fetch_json(ctx, "https://registry.npmjs.org/" +
            TOOL_REGISTRY[name] + "/latest", {"registry.npmjs.org"})["version"] for tool in tools}
    for item in config["skills"] if config["modules"]["skills"] else []:
        if item["source"] == "github_release":
            repo = item["repo"]
            if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
                raise ValueError("Invalid repository")
            url = "https://api.github.com/repos/" + repo + "/releases/latest"
            jobs[url] = lambda source=url: tx.fetch_json(ctx, source, {"api.github.com"})["tag_name"]
    latest, failed = run_jobs(jobs, deadline)
    for item in config["skills"] if config["modules"]["skills"] else []:
        if item["source"] == "github_release":
            tag = latest.get("https://api.github.com/repos/" + item["repo"] + "/releases/latest")
            if tag and tag != item.get("tag"):
                findings.append(["upstream", item["name"], tag])
    gaps.update({"upstream/" + k: v for k, v in failed.items()})
    for host, row in sorted(facts.items()):
        for key, on in config["modules"].items():
            if on and (key not in row or row[key] is None):
                gaps[host] = "Missing field: " + key
        for tool, version in row.get("ai_cli", {}).items():
            if version == "paused" or version != latest.get(tool):
                findings.append([host, tool, version, latest.get(tool), "Settings → Agents"])
        for tool, info in row.get("safety_baseline", {}).items():
            if info.get("status") == "not_configured" and shutil.which(tool) and host == "local":
                findings.append([host, tool, "missing configuration"])
            if info.get("status") == "indeterminate":
                gaps[host] = info["reason"]
            if info.get("changed"):
                findings.append([host, tool, info["changed"]])
        if "orca_settings" in row:
            catalog_data = catalog("orca-settings.catalog")
            for key, rule in catalog_data["required"].items():
                if row["orca_settings"][key] != rule["value"]:
                    findings.append([host, key, rule["page"]])
            compare.setdefault("settings", {})[host] = row["orca_settings"]
        if "skills" in row:
            names = {item["name"] for item in config["skills"]}
            plugins = {item["name"] for item in config["plugins"]}
            for key in sorted(plugins - row["plugins"].keys()):
                findings.append([host, key, "missing registered plugin"])
            for key in row["plugins"].keys() - plugins:
                unknown.append(tx.digest([host, "plugin", key, row["plugins"][key]]))
            if any(not version for version in row["plugins"].values()):
                gaps[host] = "Missing plugin version"
            compare.setdefault("plugins", {})[host] = row["plugins"]
            compare.setdefault("sources", {})[host] = row["sources"]
            entities = {}
            for entry in row["skills"]:
                name = entry["name"]
                if name not in names:
                    unknown.append(tx.digest([host, entry]))
                if not entry["valid"]:
                    findings.append([host, name, "invalid skill or link"])
                if entry["tool"] == "agents":
                    entities[name] = entry.get("tree_sha256")
            for item in config["skills"]:
                name = item["name"]
                if item["source"] == "ignored":
                    continue
                source = row["sources"].get(name)
                if item["source"] == "orca_bundled" and source and not source[2]:
                    gaps[host] = "Missing bundled version"
                if name not in entities or not source or source[0] != "home":
                    findings.append([host, name, "missing entity or source"])
                elif item.get("expected_tree_sha256", entities[name]) != entities[name]:
                    findings.append([host, name, "tree mismatch"])
                for tool in item.get("links", []):
                    if not any(e["name"] == name and e["tool"] == tool and e["link"] and e["valid"]
                               for e in row["skills"]):
                        findings.append([host, name, tool, "missing link"])
            compare.setdefault("trees", {})[host] = entities
    for key, items in compare.items():
        if len({tx.digest(value) for value in items.values()}) > 1:
            findings.append(["fleet", key, "different"])
    if gaps:
        report["topology_mode"] = "incomplete"
    report.update(findings=findings, unregistered=sorted(unknown))


def boundary(ctx):
    python = Path(sys.executable).resolve()
    script = fs.canonical_no_link_path(SCRIPTS / "fleet_ops.py")
    sha = _rt06.compute_scope_sha(canonical_python=python, canonical_script=script,
        config_dir=ctx.config_dir, state_dir=ctx.state_dir, lock_root=ctx.lock_root,
        installer_scope=ctx.self_bot_id or "global", expected_mode=ctx.install_mode)
    return python, script, sha


def resolve_target(ctx, args):
    target = {key: getattr(args, key) for key in ("bot", "bot_id", "provider", "workspace",
                                                  "repo", "project", "host")}
    if any(isinstance(v, str) and (not v.strip() or v.startswith("-")) for v in target.values()):
        raise ValueError("Invalid schedule target")
    if ctx.install_mode == "bot":
        if args.bot_id not in (None, ctx.self_bot_id) or args.project_id or args.execution_target_id:
            raise ValueError("Bot identity mismatch")
        target["bot_id"] = ctx.self_bot_id
        return target, None, "local"
    agents = remote.run_orca_routed(["agent", "list"])
    if agents.get("truncated") or not any(
            row["id"] == args.provider and row.get("available", True) and row.get("installed", True)
            and row.get("enabled", True) for row in agents["agents"]):
        raise ValueError("Provider unavailable")
    data = remote.run_orca_routed(["worktree", "list"])
    matches = [row for row in data["worktrees"]
               if (not args.workspace or row["id"] == args.workspace.removeprefix("id:"))
               and (not args.repo or row.get("repoId") == args.repo.removeprefix("id:"))
               and (not args.project or row.get("projectId") == args.project.removeprefix("id:"))
               and row.get("hostId") == (args.host or "local")]
    if data.get("truncated") or len(matches) != 1:
        raise ValueError("Expected a unique execution target")
    row = matches[0]
    fields = {k: row[k] for k in ("projectId", "executionTargetId", "executionTargetType") if k in row}
    if (not fields.get("projectId") or not fields.get("executionTargetId")
            or args.project_id and args.project_id != fields["projectId"]
            or args.execution_target_id and args.execution_target_id != fields["executionTargetId"]):
        raise ValueError("Unverified target ownership")
    return target, fields, row["hostId"]


def schedule(ctx, args, plan, config, pending):
    python, script, sha = boundary(ctx)
    target, fields, host = resolve_target(ctx, args)
    _, ownership = _rt06._target(ctx.install_mode, **target, target_fields=fields)
    hosts, ids, gaps = routes(config)
    inventory = _rt06.inspect_schedules(remote.run_orca_routed)
    binding = tx.digest([sha, ownership, host])
    command = _rt06.build_rt06_wrapper(python_exe=python, script_path=script, subcmd=SPEC.subcmd,
        binding_id=binding, scope_sha=sha, expected_mode=ctx.install_mode, outer_hard_limit=SPEC.outer_hard_limit,
        extra_flags=["--config-dir", str(ctx.config_dir), "--state-dir", str(ctx.state_dir)])
    options = dict(**target, target_fields=fields, name=args.name, timezone=args.timezone, rrule=args.rrule,
                   prompt="Run read-only fleet patrol and report findings.", enable_after_verify=args.enable_after_verify)
    expected = dict(ownership, timezone=args.timezone, rrule=args.rrule, prompt=options["prompt"],
                    precheck=dict(command=command, timeoutSeconds=SPEC.precheck_timeout))
    if args.provider:
        expected["bot"] = None
    matches = []
    for entry in inventory:
        row, decoded = entry["automation"], entry["decoded"] or {}
        if (decoded.get("scope_sha") == sha or decoded.get("binding_id") == binding
                or (decoded.get("script_path") == str(script) and decoded.get("expected_mode") == ctx.install_mode)
                or row.get("name") == args.name):
            if any(row.get(k) != v for k, v in expected.items()) or type(row.get("enabled")) is not bool:
                raise ValueError("Conflicting existing automation")
            matches.append(row)
    if len(matches) > 1:
        raise ValueError("Ambiguous automation ownership")
    existing = matches[0] if matches else None
    marker = ctx.state_dir / "bindings" / (binding + ".json")
    known = tx.read(marker)
    if known and (not existing or existing["id"] != known["id"]):
        raise ValueError("Recorded automation missing or replaced")
    for prior in pending:
        prior_id = (prior.get("receipt", {}).get("schedule", {}).get("id")
                    or prior["intent"].get("existing_id"))
        if (not existing or prior["intent"]["binding_id"] != binding
                or prior_id and prior_id != existing["id"]):
            raise ValueError("Cannot reconcile missing or changed automation")
    plan.details.update(**options, binding_id=binding, scope_sha=sha, precheck_timeout=SPEC.precheck_timeout,
                        inventory_sha256=tx.digest(inventory), selected_hosts=ids, gaps=gaps, target_host=host,
                        existing_id=existing and existing["id"], reconcile=sorted(r["tx_id"] for r in pending),
                        discovered_hosts=sorted(hosts), recovery_note="Check the automation ID before retrying.")

    def resume(identifier):
        errors = (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
        owner_keys = ("bot", "agentId", "workspaceMode", "workspaceId", "projectId",
                      "executionTargetType", "executionTargetId")
        # Inventory already matched expected. A renamed plan still resumes the original name.
        fields = dict(expected, name=existing.get("name"))

        def run(action, *flags):
            return remote.run_orca_routed(["automations", action, identifier, *flags], environment="local")

        def read():
            result = run("show")
            return result.get("automation") if isinstance(result, dict) else None

        def same_source(row):
            return (isinstance(row, dict) and row.get("id") == identifier
                    and isinstance(row.get("precheck"), dict) and row["precheck"].get("command") == command
                    and all(row.get(key) == existing.get(key) for key in owner_keys))

        def verified(row, target_enabled):
            return (same_source(row) and row.get("enabled") is target_enabled
                    and all(row.get(key) == value for key, value in fields.items()))

        try:
            before = read()
        except errors:
            return "outcome_unknown"
        if not verified(before, False):
            return "outcome_unknown"
        try:
            run("edit", "--enabled")
        except errors:
            # A lost edit receipt does not establish whether the change took effect.
            pass
        for attempt in range(2):
            try:
                current = read()
            except errors:
                continue
            if not same_source(current):
                return "outcome_unknown"
            if attempt == 0 and verified(current, True):
                return "enabled_verified"
            # The second read only checks ownership before attempting to stop.
            break
        try:
            run("edit", "--disabled")
        except errors:
            pass
        try:
            final = read()
        except errors:
            return "outcome_unknown"
        if same_source(final) and final.get("enabled") is False:
            return "disabled_reverted"
        return "outcome_unknown"

    def apply_schedule():
        if existing:
            identifier = existing["id"]
            if not existing["enabled"] and args.enable_after_verify:
                status = resume(identifier)
            else:
                status = "enabled_verified" if existing["enabled"] else "disabled_verified"
            receipt = dict(id=identifier, status=status)
        else:
            receipt = _rt06.create_and_verify_schedule(remote.run_orca_routed, spec=SPEC, command=command, **options)
        outcome = receipt["status"]
        if outcome == "outcome_unknown":
            return 3, dict(status="recovery_required", schedule=receipt)
        if outcome == "disabled_reverted":
            return 1, dict(status="disabled_reverted", schedule=receipt, changed_any=True)
        tx.save(marker, dict(scope_sha=sha, mode=ctx.install_mode, id=receipt["id"]))
        for record in pending:
            record.update(decision="committed", receipt=receipt, reconciled=True)
            tx.write_record(tx.ledger(ctx, record["tx_id"]), record)
        return 0, dict(status="verified_committed", schedule=receipt, changed_any=True,
                       binding_id=binding, scope_sha=sha)

    if not existing or pending or not known or (args.enable_after_verify and not existing["enabled"]):
        plan.after = apply_schedule


def report_fingerprint(report):
    return tx.digest([report["findings"], report["new_unregistered"]])


def patrol(ctx, args, config):
    params = (args.binding_id, args.expect_scope_sha, args.expected_mode)
    if any(v is not None for v in params):
        if not args.precheck or not all(params) or not re.fullmatch("[a-f0-9]{64}", args.binding_id):
            raise ValueError("Incomplete binding")
        binding = tx.read(ctx.state_dir / "bindings" / (args.binding_id + ".json"))
        if (not binding or args.expected_mode != ctx.install_mode or binding["mode"] != ctx.install_mode
                or args.expect_scope_sha != boundary(ctx)[2] or args.expect_scope_sha != binding["scope_sha"]):
            raise ValueError("Execution boundary mismatch")
    meta_path, latest = ctx.state_dir / "patrol-meta.json", ctx.state_dir / "latest-patrol.json"
    with tx.state_lock(ctx):
        meta = tx.read(meta_path, dict(last_reported=None, seen_unregistered=[], last_run={}))
        last = meta["last_run"]
        if args.mark_reported:
            report = tx.read(latest)
            if (not args.run_id or args.run_id != last["run_id"] or args.run_id != report["run_id"]
                    or not last["finished_at"] or report["fingerprint"] != last["fingerprint"]
                    or report_fingerprint(report) != last["fingerprint"]
                    or tx.digest(report) != last["report_sha256"]
                    or report["gaps"]):
                raise ValueError("Stale or incomplete report")
            meta.update(last_reported=tx.digest(report["findings"]) if report["findings"] else None,
                        seen_unregistered=sorted(set(meta["seen_unregistered"]) | set(report["new_unregistered"])))
            tx.save(meta_path, meta)
            return 0, dict(status="reported", run_id=args.run_id)
        if last and not last.get("finished_at"):
            meta["last_crash"] = last
        run = dict(run_id=uuid.uuid4().hex, seq=last.get("seq", 0)+1, started_at=time.time(), finished_at=None)
        meta["last_run"] = run
        tx.save(meta_path, meta)
    report = survey_fleet(ctx, config, precheck=args.precheck)
    with tx.state_lock(ctx):
        meta = tx.read(meta_path)
        if meta["last_run"]["run_id"] != run["run_id"] or tx.configuration(ctx)[2] != config:
            raise ValueError("Superseded run or changed configuration")
        new = sorted(set(report["unregistered"]) - set(meta["seen_unregistered"]))
        fingerprint = tx.digest([report["findings"], new])
        clean = not (new or report["findings"] or report["gaps"])
        silent = clean or (not report["gaps"] and not new and meta["last_reported"] == tx.digest(report["findings"]))
        if clean:
            meta["last_reported"] = None
        report.update(run_id=run["run_id"], fingerprint=fingerprint, new_unregistered=new,
                      status="incomplete" if report["gaps"] else "CLEAN" if clean else "findings")
        run.update(finished_at=time.time(), fingerprint=fingerprint, report_sha256=tx.digest(report))
        meta["last_run"] = run
        tx.save(latest, report)
        tx.save(meta_path, meta)
    if report["gaps"]:
        return 1, report
    return (42 if args.precheck and silent else 0), report


def local_plan(ctx, command, config):
    plan = tx.Plan(ctx, command)
    module = "skills" if command == "skills-apply" else "safety_baseline"
    if CAPABILITIES[module] != "write" or not config["modules"][module]:
        raise ValueError("Module disabled")
    if command == "skills-apply":
        skills_ops.apply_skills(plan, config)
    elif command == "baseline-apply":
        plan.details["differences"] = baseline_ops.inspect_baselines(config, catalog("safety-baseline.catalog"), plan)
    else:
        raise ValueError("Invalid host operation")
    return plan


def verified_host(request):
    target = request.get("target_host")
    local = [h for h in remote.discover_hosts() if h["kind"] == "local"]
    if (not target or target == "local" or target not in request["scope"] or len(local) != 1
            or local[0].get("hostId", local[0]["id"]) != target or local[0].get("needs_verification")):
        raise ValueError("Unverified host identity")
    return target


def batch(ctx, request):
    from types import SimpleNamespace
    if ctx.install_root is not None:
        raise ValueError("Expected memory package")
    if request["op"] == "collect":
        target = verified_host(request)
        facts = collect(request["config"], request["scan"], request["multi"])
        return dict(facts, target_host=target)
    args = SimpleNamespace(apply=request["op"] == "commit", expect_plan_digest=request.get("approval"))

    def build():
        if request["op"] not in ("preview", "commit"):
            raise ValueError("Invalid batch operation")
        target = verified_host(request)
        config = tx.configuration(ctx)[2]
        if (not config or tx.digest([config["skills"], config["plugins"]]) != request["registry"]
                or selected(config) != request["scope"]):
            raise ValueError("Remote registry or scope mismatch")
        plan = local_plan(ctx, request["command"], config)
        plan.details["target_host"] = target
        return plan

    try:
        code, result = tx.run_gated_write(ctx, args, build)
        result["target_host"] = request["target_host"]
    except tx.RecoveryRequired as exc:
        code, result = 3, dict(status="recovery_required", error=str(exc))
    except Exception as exc:
        code, result = 2, dict(status="blocked", error=str(exc))
    return dict(code=code, result=result, target_host=request.get("target_host"))


def fleet_plan(ctx, command, config):
    hosts, ids, gaps = routes(config)
    if gaps:
        raise ValueError("Incomplete approved scope: " + ", ".join(gaps))
    plan = local_plan(ctx, command, config) if "local" in ids else tx.Plan(ctx, command)
    plan.details["selected_hosts"] = ids
    others = [key for key in ids if key != "local"]
    plan.details["routes"] = {key: hosts[key]["platform"] for key in ids}
    if not others:
        return plan
    payload = package_bytes()
    request = dict(op="preview", command=command, registry=tx.digest([config["skills"], config["plugins"]]), scope=ids)
    jobs = {key: lambda host=hosts[key]: dispatch(host, payload, dict(request, target_host=host["id"])) for key in others}
    responses, failed = run_jobs(jobs, time.monotonic()+90)
    if failed or any(row["code"] for row in responses.values()):
        raise ValueError("Incomplete remote preview")
    previews = {key: responses[key]["result"] for key in others}
    all_plans = list(previews.values())
    if "local" in ids:
        all_plans.append(plan.preview())
    for item in config["skills"] if command == "skills-apply" else []:
        if item["source"] in ("local_only", "ignored"):
            continue
        hashes = {change["expected"]["expected_tree_sha256"] for preview in all_plans
                  for change in preview["changes"] if "expected_tree_sha256" in change["expected"]
                  and re.split(r"[/\\]", change["path"])[-1] == item["name"]}
        hashes.update(preview["expected_trees"][item["name"]] for preview in all_plans
                      if item["name"] in preview.get("expected_trees", {}))
        if len(hashes) > 1:
            versions = {p.get("app_version") for p in all_plans}
            if item["source"] == "orca_bundled" and None not in versions and len(versions) > 1:
                raise ValueError("ORCA_APP_VERSION_SKEW")
            raise ValueError("Inconsistent expected tree")
    for key, preview in previews.items():
        if preview.get("target_host") != key or responses[key].get("target_host") != key:
            raise ValueError("Misrouted remote preview")
    plan.details["remote_plans"] = previews
    plugins = plan.after

    def serial():
        receipts = {}
        changed = bool(plan.changes)
        for key in others:
            reply = dispatch(hosts[key], payload, dict(request, op="commit", target_host=key, approval=previews[key]["plan_digest"]))
            if reply.get("target_host") != key:
                raise tx.RecoveryRequired("Misrouted commit receipt")
            receipts[key] = reply["result"]
            changed = changed or reply["result"].get("changed_any", False)
            if reply["code"]:
                return reply["code"], dict(status=reply["result"]["status"], hosts=receipts, changed_any=changed)
        if plugins:
            code, result = plugins()
            return code, dict(result, hosts=receipts, changed_any=changed or result["changed_any"])
        return 0, dict(status="verified_committed" if changed else "no_change", hosts=receipts, changed_any=changed)

    plan.after = serial
    return plan


def build_plan(ctx, args, draft):
    if args.command == "rollback":
        return tx.rollback_plan(ctx, args.tx_id)
    plan = tx.Plan(ctx, args.command)
    pending = [] if args.command == "schedule-apply" else None
    base, overlay, config = tx.configuration(ctx, pending)
    if args.command == "setup-apply":
        if base is not None:
            validate_catalogs(config)
        if args.patch_stdin:
            if not base:
                raise ValueError("A patch requires existing configuration")
            updated, masked = common.apply_config_patch(base, draft, overrides=overlay)
        else:
            if draft is None and base is not None:
                raise ValueError("Supply a complete draft or a patch for existing configuration")
            updated = draft if draft is not None else catalog("config.example")
            _, masked = common.apply_config_patch({}, updated, allowed_keys=updated, overrides=overlay)
        active = tx.effective(updated, overlay)
        validate_catalogs(active)
        plan.details.update(scope_boundary_changed=False, overrides_shadowed_keys=masked,
                            scope_note="This change does not verify any live schedule.",
                            changed_fields=sorted(k for k in updated if tx.digest(updated[k]) != tx.digest((base or {}).get(k))),
                            draft_modules=updated["modules"], draft_hosts=updated["hosts"],
                            modules=active["modules"], hosts=active["hosts"], effective_sha256=tx.digest(active))
        plan.config(updated)
        return plan
    if not config:
        raise ValueError("Run setup-apply first")
    validate_catalogs(config)
    if args.command == "schedule-apply":
        schedule(ctx, args, plan, config, pending)
    elif args.command == "skills-migrate":
        if not config["modules"]["skills"] or selected(config) != ["local"]:
            raise ValueError("Migration requires local skills scope")
        skills_ops.migrate(plan, base, config, args.stage, draft or {})
    else:
        return fleet_plan(ctx, args.command, config)
    return plan
