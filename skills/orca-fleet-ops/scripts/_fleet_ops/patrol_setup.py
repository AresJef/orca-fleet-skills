"""Inventory, reporting, configuration and verified local schedules."""
from dataclasses import replace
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
WORK_BUDGET = SPEC.work_soft_limit
CLEANUP_BUDGET = SPEC.self_cleanup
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


def providers():
    data = remote.run_orca_routed(["agent", "installed"], timeout=5)
    if data.get("truncated"):
        raise ValueError("Incomplete installed providers")
    return [row["id"] for row in data["agents"] if row.get("id") and row.get("enabled", True)
            and row.get("available", True) and row.get("installed", True)]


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
    workspaces, agents = [], []
    if available:
        try:
            agents = providers()
        except Exception:
            pass
        try:
            rows = remote.run_orca_routed(["worktree", "list"], timeout=5)["worktrees"]
            workspaces = [r["id"] for r in rows if r.get("hostId") == "local" and r.get("id")]
        except Exception:
            pass
    return common.build_local_only_payload(
        package=tx.PACKAGE, install_mode=ctx.install_mode, config_path=ctx.config_location,
        config_state=state, blocked_reason=reason, orca_available=available,
        current_worktree=os.getenv("ORCA_WORKTREE_ID"), existing_workspaces=workspaces,
        installed_providers=agents)


def user_data():
    if os.getenv("ORCA_USER_DATA_PATH"):
        return tx.public_path(os.environ["ORCA_USER_DATA_PATH"])
    if os.name == "nt":
        base = Path(os.environ["APPDATA"])
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    return tx.public_path(base / "orca")


def db_path():
    base = user_data()
    index = tx.read(base / "orca-profile-index.json", {"activeProfileId": "local-default"})
    profile = index["activeProfileId"]
    if not isinstance(profile, str) or len(fs.validate_portable_relpath(profile).parts) != 1:
        raise ValueError("Invalid active profile")
    return fs.canonical_no_link_path(base / "profiles" / profile / "profile-state.db")


def settings(keys):
    path = db_path()
    fs.ensure_single_hardlink(path)
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA busy_timeout = 2000")
        rows = db.execute("SELECT payload FROM profile_state_documents WHERE domain='settings'").fetchmany(2)
        if len(rows) != 1:
            raise ValueError("Missing or ambiguous settings document")
        document = fs.loads_strict_json(rows[0][0])
        if not isinstance(document, dict):
            raise ValueError("Invalid settings document")
    finally:
        db.close()
    if path != db_path():
        raise ValueError("Active profile changed")
    values = {}
    for key in keys:
        value = document
        for part in key.split("."):
            if not isinstance(value, dict) or part not in value:
                value = {"status": "unset"}
                break
            value = value[part]
        values[key] = value
    return values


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
    facts = {}
    enabled = config["modules"]
    if scan:
        facts.update(tools={k: shutil.which(k) for k in TOOL_REGISTRY}, profile_database=str(db_path()))
    elif enabled["ai_cli"]:
        facts["ai_cli"] = cli_versions(config)
    if scan or enabled["skills"]:
        facts["skills"] = skills_ops.inventory()
        plugins = {item["pluginKey"]: item.get("version") for item in skills_ops.plugins()}
        facts["plugins"] = list(plugins) if scan else plugins
        facts["sources"] = skills_ops.installed_sources()
        _, updates = skills_ops.native_update([])
        facts["bundled_digests"] = {name: item["digest"] for name, item in updates.items()}
        facts["bundled_pending"] = {name: [op["kind"] for op in item["ops"] if op["kind"] != "keep"]
                                    for name, item in updates.items()}
        if scan:
            facts["bundled"] = list(updates)
    if not scan and enabled["safety_baseline"]:
        facts["safety_baseline"] = baseline_ops.inspect_baselines(config, catalog("safety-baseline.catalog"))
    if enabled["orca_settings"]:
        keys = list(catalog("orca-settings.catalog")["required"])
        facts["orca_settings"] = settings(keys + (config["orcaSettings"] if multi else []))
    return facts


def run_jobs(jobs, deadline):
    results = queue.Queue()

    def worker(key, job):
        try:
            if time.monotonic() >= deadline:
                raise TimeoutError("timeout")
            value = job()
            if time.monotonic() >= deadline:
                raise TimeoutError("timeout")
            results.put((key, value, None))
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


def routes(config, survey=None, deadline=None):
    if survey:
        rows = survey["hosts"]
    elif deadline is None:
        rows = remote.discover_hosts()
    else:
        # Discovery may query several hosts with unknown platforms.
        discovered, errors = run_jobs({"hosts": remote.discover_hosts}, deadline)
        if errors:
            raise RuntimeError(errors["hosts"])
        rows = discovered["hosts"]
    hosts = {r["id"]: dict(r) for r in rows}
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
        elif key != "local" and deadline is not None:
            try:
                if not host.get("machineName"):
                    info = remote.run_orca_cli_minimal(["host", "name", "--environment", key, "--json"],
                                                       timeout=remote._remaining(deadline, 15))
                    if info["platform"] != host["platform"]:
                        raise ValueError("Host platform changed")
                    host["machineName"] = info["machineName"]
                host_anchor(host)
            except Exception as exc:
                gaps[key] = "Unverified host: " + str(exc)
    if not ids or len(set(ids)) != len(ids):
        raise ValueError("No selected hosts")
    return hosts, ids, gaps


def host_anchor(host):
    name = host.get("machineName")
    if (not isinstance(name, str) or not name.strip() or host.get("needs_verification")
            or host.get("platform") not in ("darwin", "linux", "windows", "win32")):
        raise ValueError("Missing host identity")
    return dict(machineName=name, platform=host["platform"])


def cleanup_gaps(tracker, hosts, gaps):
    cleanup = tracker.close_all(deadline=time.monotonic() + CLEANUP_BUDGET)
    if cleanup["verified_clean"] and not cleanup.get("errors"):
        return
    reasons = {}
    for field in ("remaining", "interpreter_unverified", "create_unverified", "errors"):
        for entry in cleanup.get(field, []):
            key = entry["host_id"] if isinstance(entry, dict) else entry[0]
            reasons.setdefault(key, set()).add(field)
    if cleanup.get("creating") or not reasons:
        for key in hosts:
            reasons.setdefault(key, set()).add("creating" if cleanup.get("creating") else "unknown")
    for key, fields in reasons.items():
        reason = "Remote cleanup unverified: " + ", ".join(sorted(fields))
        gaps[key] = gaps[key] + " / " + reason if key in gaps else reason


def tracked_jobs(jobs, deadline):
    tracker = remote.RemoteSessionTracker()
    gaps = {}
    try:
        tasks = {key: lambda job=job: job(tracker) for key, job in jobs.items()}
        results, gaps = run_jobs(tasks, deadline)
    finally:
        cleanup_gaps(tracker, jobs.keys() - {"local"}, gaps)
    return results, gaps


def dispatch(host, payload, request, *, deadline, tracker):
    request = dict(request, host_anchor=host_anchor(host))
    output = remote.run_memory_zip_dispatch(host["id"], host["platform"], payload, args=("batch",),
                                            stdin=common.canonical_json_bytes(request), deadline=deadline,
                                            tracker=tracker)
    response = fs.loads_strict_json(output.decode())
    if response.get("target_host") != host["id"]:
        raise ValueError("Unexpected remote identity")
    return response


def survey_fleet(ctx, config, scan=False, survey=None, precheck=False):
    deadline = time.monotonic() + WORK_BUDGET
    try:
        hosts, ids, gaps = routes(config, survey, deadline)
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
            jobs[key] = lambda tracker: collect(config, scan, len(ids) > 1)
        else:
            if payload is None:
                payload = package_bytes()
            jobs[key] = lambda tracker, host=hosts[key]: dispatch(
                host, payload, dict(request, target_host=host["id"]), deadline=deadline, tracker=tracker)
    facts, failed = tracked_jobs(jobs, deadline)
    gaps.update(failed)
    topology = "single" if ids == ["local"] else "fleet"
    result = dict(topology_mode="incomplete" if gaps else topology, selected_hosts=ids,
                  facts=facts, gaps=gaps, target_count=len(ids), sampled_count=len(facts))
    if scan:
        fields = ("id", "kind", "platform", "machineName", "online", "status", "needs_verification")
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

    def gap(host, reason):
        gaps[host] = gaps[host] + " / " + reason if host in gaps else reason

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
                gap(host, "Missing field: " + key)
        for tool, version in row.get("ai_cli", {}).items():
            if version == "paused" or version != latest.get(tool):
                findings.append([host, tool, version, latest.get(tool), "Settings → Agents"])
        for tool, info in row.get("safety_baseline", {}).items():
            if info.get("status") == "not_configured" and shutil.which(tool) and host == "local":
                findings.append([host, tool, "missing configuration"])
            if info.get("status") == "indeterminate":
                gap(host, info["reason"])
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
                gap(host, "Missing plugin version")
            compare.setdefault("plugins", {})[host] = row["plugins"]
            compare.setdefault("sources", {})[host] = row["sources"]
            compare.setdefault("bundled_digests", {})[host] = row["bundled_digests"]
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
                if item["source"] == "orca_bundled":
                    if name not in row["bundled_digests"]:
                        gap(host, "Missing native plan: " + name)
                    elif row["bundled_pending"][name]:
                        findings.append([host, name, "native update", row["bundled_pending"][name]])
                if name not in entities or "home" not in row["sources"].get(name, {}):
                    findings.append([host, name, "missing entity or source"])
                elif item.get("expected_tree_sha256", entities[name]) != entities[name]:
                    findings.append([host, name, "tree mismatch"])
                for tool in item.get("links", []):
                    if not any(e["name"] == name and e["tool"] == tool and e["link"] and e["valid"]
                               for e in row["skills"]):
                        findings.append([host, name, tool, "missing link"])
            compare.setdefault("trees", {})[host] = entities
    for key, items in compare.items():
        if key == "bundled_digests":
            for name in sorted({name for group in items.values() for name in group}):
                if len({group[name] for group in items.values() if name in group}) > 1:
                    findings.append(["fleet", name, "ORCA_APP_VERSION_SKEW"])
        elif len({tx.digest(value) for value in items.values()}) > 1:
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
    if args.provider not in providers():
        raise ValueError("Provider unavailable")
    data = remote.run_orca_routed(["worktree", "list"])
    matches = []
    if args.project and not args.host:
        project_hosts = {row.get("hostId") for row in data["worktrees"]
                         if row.get("projectId") == args.project.removeprefix("id:")}
        if len(project_hosts) > 1:
            raise ValueError("Select an explicit project host")
    for row in data["worktrees"]:
        identity = row.get("identity")
        alias = identity.get("key") if isinstance(identity, dict) else identity
        if (row.get("hostId") != (args.host or "local") or row.get("isArchived") or not row.get("id")
                or args.workspace and args.workspace.removeprefix("id:") not in (row["id"], alias)
                or args.repo and row.get("repoId") != args.repo.removeprefix("id:")
                or args.project and row.get("projectId") != args.project.removeprefix("id:")):
            continue
        matches.append(row)
    setups = {(r.get("projectId"), r.get("projectHostSetupId"), r.get("repoId")) for r in matches}
    if data.get("truncated") or len(setups) != 1 or (args.workspace and len(matches) != 1):
        raise ValueError("Expected a unique execution target")
    row = matches[0]
    project, setup, repo = setups.pop()
    if (args.project_id and args.project_id != project
            or args.execution_target_id and args.execution_target_id != setup):
        raise ValueError("Unverified target ownership")
    if args.workspace:
        target["workspace"] = "id:" + row["id"]
        fields = {}
        if args.project_id:
            fields["projectId"] = project
        if args.execution_target_id:
            fields["executionTargetId"] = setup
    else:
        if not project or not setup or not repo:
            raise ValueError("Missing project host setup")
        fields = dict(projectId=project, executionTargetId=setup)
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
    retired = set()
    for entry in inventory:
        row, decoded = entry["automation"], entry["decoded"] or {}
        if (decoded.get("scope_sha") == sha or decoded.get("binding_id") == binding
                or (decoded.get("script_path") == str(script) and decoded.get("expected_mode") == ctx.install_mode)
                or row.get("name") == args.name):
            if (decoded.get("script_path") == str(script) and decoded.get("expected_mode") == ctx.install_mode
                    and decoded.get("subcmd") == SPEC.subcmd and row.get("enabled") is False
                    and decoded["scope_sha"] != sha and decoded["binding_id"] != binding):
                old = decoded["binding_id"]
                flags = decoded["extra_flags"]
                if (old in retired or not row.get("id") or old != tx.digest([decoded["scope_sha"], ownership, host])
                        or any(row.get(k) != v for k, v in ownership.items())
                        or len(flags) != 4 or flags[::2] != ["--config-dir", "--state-dir"]):
                    raise ValueError("Ambiguous retired automation")
                old_config, old_state = tx.public_path(flags[1]), tx.public_path(flags[3])
                prior_ctx = replace(ctx, config_dir=old_config, state_dir=old_state,
                                    config_location=old_config / "config.json")
                tx.configuration(prior_ctx)
                marker = tx.read(old_state / "bindings" / (old + ".json"))
                if marker != dict(scope_sha=decoded["scope_sha"], mode=ctx.install_mode, id=row["id"]):
                    raise ValueError("Unverified retired automation")
                retired.add(old)
                continue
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
    plan.details.update(**options, retired_bindings=sorted(retired), binding_id=binding, scope_sha=sha,
                        precheck_timeout=SPEC.precheck_timeout,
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


def check_module(command, config):
    if command not in ("skills-apply", "baseline-apply"):
        raise ValueError("Invalid host operation")
    module = "skills" if command == "skills-apply" else "safety_baseline"
    if CAPABILITIES[module] != "write" or config["modules"][module] is not True:
        raise ValueError("Module disabled")


def local_plan(ctx, command, config):
    check_module(command, config)
    plan = tx.Plan(ctx, command)
    if command == "skills-apply":
        skills_ops.apply_skills(plan, config)
    else:
        plan.details["differences"] = baseline_ops.inspect_baselines(config, catalog("safety-baseline.catalog"), plan)
    return plan


def verified_host(request):
    target = request.get("target_host")
    local = [h for h in remote.discover_hosts() if h["kind"] == "local"]
    if (not target or target == "local" or target not in request["scope"] or len(local) != 1
            or local[0]["id"] != "local" or host_anchor(local[0]) != request.get("host_anchor")):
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
        plan.details.update(target_host=target, host_anchor=request["host_anchor"])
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
    check_module(command, config)
    deadline = time.monotonic() + WORK_BUDGET
    hosts, ids, gaps = routes(config, deadline=deadline)
    if gaps:
        raise ValueError("Incomplete approved scope: " + ", ".join(gaps))
    plan = local_plan(ctx, command, config) if "local" in ids else tx.Plan(ctx, command)
    plan.details["selected_hosts"] = ids
    others = [key for key in ids if key != "local"]
    plan.details["routes"] = {key: hosts[key]["platform"] for key in ids}
    if not others:
        return plan
    plan.details["host_anchors"] = {key: host_anchor(hosts[key]) for key in others}
    payload = package_bytes()
    request = dict(op="preview", command=command, registry=tx.digest([config["skills"], config["plugins"]]), scope=ids)
    jobs = {key: lambda tracker, host=hosts[key]: dispatch(
        host, payload, dict(request, target_host=host["id"]), deadline=deadline, tracker=tracker)
        for key in others}
    responses, failed = tracked_jobs(jobs, deadline)
    if failed or any(row["code"] for row in responses.values()):
        raise ValueError("Incomplete remote preview: " + str(failed))
    previews = {key: responses[key]["result"] for key in others}
    all_plans = list(previews.values())
    if "local" in ids:
        all_plans.append(plan.preview())
    for item in config["skills"] if command == "skills-apply" else []:
        if item["source"] in ("local_only", "ignored"):
            continue
        if item["source"] == "orca_bundled":
            versions = {preview["bundled_digests"][item["name"]] for preview in all_plans}
            if len(versions) > 1:
                raise ValueError("ORCA_APP_VERSION_SKEW")
        hashes = {change["expected"]["expected_tree_sha256"] for preview in all_plans
                  for change in preview["changes"] if "expected_tree_sha256" in change["expected"]
                  and re.split(r"[/\\]", change["path"])[-1] == item["name"]}
        hashes.update(preview["expected_trees"][item["name"]] for preview in all_plans
                      if item["name"] in preview.get("expected_trees", {}))
        if len(hashes) > 1:
            raise ValueError("Inconsistent expected tree")
    for key, preview in previews.items():
        if (preview.get("target_host") != key or responses[key].get("target_host") != key
                or preview.get("host_anchor") != plan.details["host_anchors"][key]):
            raise ValueError("Misrouted remote preview")
    plan.details["remote_plans"] = previews
    plugins = plan.after

    def serial():
        receipts = {}
        changed = bool(plan.changes)
        tracker = remote.RemoteSessionTracker()
        commit_deadline = time.monotonic() + WORK_BUDGET
        cleanup = {}
        try:
            for key in others:
                commit = dict(request, op="commit", target_host=key, approval=previews[key]["plan_digest"])
                reply = dispatch(hosts[key], payload, commit, deadline=commit_deadline, tracker=tracker)
                if reply.get("target_host") != key:
                    raise tx.RecoveryRequired("Misrouted commit receipt")
                receipts[key] = reply["result"]
                changed = changed or reply["result"].get("changed_any", False)
                if reply["code"]:
                    return reply["code"], dict(status=reply["result"]["status"], hosts=receipts, changed_any=changed)
        finally:
            cleanup_gaps(tracker, others, cleanup)
            if cleanup:
                raise tx.RecoveryRequired(str(cleanup))
        if plugins:
            code, result = plugins()
            return code, dict(result, hosts=receipts, changed_any=changed or result["changed_any"])
        return 0, dict(status="verified_committed" if changed else "no_change", hosts=receipts, changed_any=changed)

    plan.after = serial
    return plan


def validate_patch(draft):
    if not isinstance(draft, dict) or draft.keys() - tx.FIELDS:
        raise ValueError("Invalid main configuration patch")
    tx.validate(draft, partial=True)
    if set(draft.get("orcaSettings", [])) - catalog("orca-settings.catalog")["optional"].keys():
        raise ValueError("Unknown setting")
    if draft.get("aiCliStates", {}).keys() - TOOL_REGISTRY.keys():
        raise ValueError("Unknown CLI tool")
    safety = catalog("safety-baseline.catalog")
    if set(draft.get("safetyBaseline", [])) - safety.keys():
        raise ValueError("Unknown safety baseline")
    for tool, values in draft.get("baselineValues", {}).items():
        if tool not in safety or any(not re.fullmatch(baseline_ops._KEY, k.encode()) for k in values):
            raise ValueError("Invalid baseline key")
    migration = draft.get("migration")
    if migration and (migration.keys() - {"stage", "selected", "id"} or type(migration["stage"]) is not int):
        raise ValueError("Invalid migration patch")
    for item in draft.get("skills", []):
        fields = {"name", "source", "links", "expected_tree_sha256"}
        if item["source"] == "zip":
            fields.update(("archive", "sha256", "subdir"))
        elif item["source"] == "github_release":
            fields.update(("repo", "tag", "subdir"))
        if item.keys() - fields:
            raise ValueError("Unknown skill field")
    if any(row.keys() - {"name", "update"} for row in draft.get("plugins", [])):
        raise ValueError("Unknown plugin field")
    if "examples" in draft:
        def check_example(value, template):
            if type(value) is not type(template):
                raise ValueError("Invalid example value")
            if isinstance(value, dict):
                if value.keys() - template.keys():
                    raise ValueError("Unknown example field")
                for key, child in value.items():
                    check_example(child, template[key])
            if isinstance(value, list) and any(not isinstance(v, str) for v in value):
                raise ValueError("Invalid example list")
        check_example(draft["examples"], catalog("config.example")["examples"])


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
            validate_patch(draft)
            updated, masked = common.apply_config_patch(base, draft, allowed_keys=draft, overrides=overlay)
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
