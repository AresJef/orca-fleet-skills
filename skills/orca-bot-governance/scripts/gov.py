"""Manual Bot governance. All writes consume a previously reviewed plan."""
import sys
sys.dont_write_bytecode = True

import argparse
import hashlib
import json
from pathlib import Path
import stat


def early_entry():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--self-check", action="store_true")
    group.add_argument("--finalize-self-tx", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--phase", choices=("pre", "post", "rollback_check", "rollback_verify"))
    parser.add_argument("--decision", choices=("committed", "rolled_back"))
    args = parser.parse_args()
    if args.self_check:
        if not args.manifest or not args.phase or args.decision:
            parser.error("Expected manifest and phase")
        phase = args.phase
    else:
        if args.manifest or args.phase or not args.decision:
            parser.error("Expected decision")
        phase = "post" if args.decision == "committed" else "rollback_verify"
    path = args.manifest or args.finalize_self_tx
    manifest = json.loads(path.read_bytes())
    root = Path(manifest["old_path" if phase == "rollback_check" else "live_path"])
    if root / "scripts/gov.py" != Path(__file__).resolve():
        raise ValueError("Unexpected self entry")
    hashes = manifest["after" if phase == "post" else "before"]["files"]
    scripts = root / "scripts"
    actual = set()
    folders = [scripts]
    while folders:
        folder = folders.pop()
        for item in folder.iterdir():
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("Unexpected link")
            if stat.S_ISDIR(info.st_mode):
                folders.append(item)
                continue
            key = item.relative_to(root).as_posix()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or hashlib.sha256(item.read_bytes()).hexdigest() != hashes[key]):
                raise ValueError("Self source drift")
            actual.add(key)
    if ("scripts/_target_ops.py" not in actual
            or actual != {k for k in hashes if k.startswith("scripts/")}):
        raise ValueError("Missing self sources")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import importlib.util
    spec = importlib.util.spec_from_file_location("_target_ops", scripts / "_target_ops.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules["_target_ops"] = module
    for key in actual:
        if key.endswith(".py"):
            compile((root / key).read_bytes(), key, "exec")
    # Exercise normal imports without entering CLI discovery or reading configuration.
    import runpy
    runpy.run_path(str(scripts / "gov.py"), run_name="_startup_probe")
    module.self_phase(path, phase, args.decision)


if __name__ == "__main__" and sys.argv[1:2] in (["--self-check"], ["--finalize-self-tx"]):
    early_entry()
    raise SystemExit(0)

import os
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _target_ops as fs
from _obg import _config_state as state
from _obg import _sources as sources
from _shared import _fleet_common as common
from _shared import _orca_remote as remote


COMMANDS = {"setup": ("scan",), "config": ("apply",),
            "soul": ("validate", "check", "sync", "adopt", "tag"),
            "skills": ("check", "sync", "uninstall"), "rollout": (),
            "rollback": (), "cleanup-backups": ()}


def parse(argv):
    parser = argparse.ArgumentParser(allow_abbrev=False, argument_default=argparse.SUPPRESS)
    parser.add_argument("group", choices=COMMANDS)
    parser.add_argument("action", nargs="?")
    parser.add_argument("--bot", "--target", "--bot-id", dest="bot")
    for key in ("config", "state-dir", "plan-file", "template", "skill", "sections", "host", "tx-id"):
        parser.add_argument("--" + key)
    for key in ("apply", "dry-run", "local-only", "survey-stdin", "patch-stdin", "include-custom",
                "allow-referenced", "allow-overwrite-managed", "retag", "target-self",
                "allow-two-step-swap", "all-at-once", "json"):
        parser.add_argument("--" + key, action="store_true")
    opts = vars(parser.parse_args(argv))
    group = opts.pop("group")
    action = opts.pop("action", None)
    if not COMMANDS[group] and action and group != "rollout":
        fs.require("tx_id" not in opts, "Ambiguous transaction")
        opts["tx_id"], action = action, None
    if (COMMANDS[group] and action not in COMMANDS[group]) or (not COMMANDS[group] and action is not None):
        parser.error("Expected " + " | ".join(COMMANDS[group]))
    command = group + (" " + action if action else "")
    apply = opts.pop("apply", False)
    path = opts.pop("plan_file", None)
    config, directory = opts.pop("config", None), opts.pop("state_dir", None)
    opts.pop("json", None)
    fs.require(apply == bool(path) and not (apply and opts), "Apply requires only --apply --plan-file")
    opts.pop("dry_run", None)
    allowed = {"setup": {"local_only", "survey_stdin"}, "config": {"patch_stdin"},
               "rollback": {"tx_id"}, "cleanup-backups": {"tx_id"},
               "soul": {"host", "bot", "template"}, "skills": {"host", "bot", "skill"},
               "rollout": {"host", "bot", "template", "skill", "all_at_once"}}[group]
    if group in ("soul", "rollout") and action in ("sync", "check", None):
        allowed.update(("sections", "include_custom"))
    if group in ("skills", "rollout"):
        allowed.add("allow_two_step_swap")
    allowed.update({"soul adopt": {"allow_overwrite_managed"}, "soul tag": {"retag"},
                    "skills sync": {"target_self"}, "skills uninstall": {"allow_referenced"}}.get(command, set()))
    fs.require(opts.keys() <= allowed, "Unsupported options")
    return command, opts, path, config, directory


def setup(ctx, opts):
    result = state.local_only(ctx)
    fs.require(not (opts.get("local_only") and opts.get("survey_stdin")), "Choose one scan mode")
    if opts.get("survey_stdin"):
        survey = common.validate_survey_projection(fs.loads_strict_json(sys.stdin.read()))
        fs.require(survey.get("install_mode", ctx.install_mode) == ctx.install_mode, "Survey mode mismatch")
        result["survey"] = survey
    elif not opts.get("local_only"):
        hosts = remote.discover_hosts()
        rows = [{k: h[k] for k in ("id", "kind", "platform", "name", "online") if k in h} for h in hosts]
        result["survey"] = common.validate_survey_projection(dict(
            schema_version=1, hosts=rows, install_mode=ctx.install_mode, surveyed_at=time.time()))
        result["bots"] = [row["id"] for row in remote.list_host_bots()]
    return result


def channel(host, platform):
    if host == "local":
        return nullcontext(None)
    return remote.RemoteHostSession(host, platform, (Path(__file__).parent / "_target_ops.py").read_bytes())


def rpc(session, message):
    if session is None:
        return fs.dispatch(message)
    return fs.loads_strict_json(session.call(sources.pack(message)).decode())


def target_list(ctx, config, opts):
    selected = opts.get("host", "all")
    hosts = config["hosts"] if selected == "all" else selected.split(",")
    fs.require(set(hosts) <= set(config["hosts"]), "Host outside approved scope")
    selector = opts.get("bot", "all")
    if opts.get("target_self"):
        fs.require(ctx.self_bot_id and "local" in hosts and "bot" not in opts
                   and opts.get("skill", fs.PACKAGE) == fs.PACKAGE, "Invalid self selection")
        fs.require(ctx.install_root == ctx.bot_home / "skills" / fs.PACKAGE, "Wrong installation")
        return [("local", sys.platform, ctx.self_bot_id)]
    platforms = {"local": sys.platform}
    if set(hosts) != {"local"}:
        platforms.update({h["id"]: h["platform"] for h in remote.discover_hosts()
                          if not h["needs_verification"] and h.get("online", True)})
    result = []
    for host in hosts:
        platform = platforms[host]
        if selector == "all":
            ids = [row["id"] for row in remote.list_host_bots(host)]
        else:
            ids = state.unique_list(selector.split(","))
            if host != "local":
                available = {row["id"] for row in remote.list_host_bots(host)}
                ids = [key for key in ids if key in available]
        result.extend((host, platform, fs.identifier(key)) for key in ids)
    fs.require(result and len(set(result)) == len(result), "No targets or repeated target")
    if selector != "all":
        fs.require({row[2] for row in result} == set(selector.split(",")), "Missing selected Bot")
    return result


def preview_host(ctx, host, rows, blobs, inventory=None):
    messages = []
    with channel(host, rows[0]["platform"]) as session:
        if inventory is not None:
            bots, registered = inventory
            installed = rpc(session, dict(op="inventory", bots=bots))
            unknown = {key: sorted(set(names) - registered) for key, names in installed.items()}
        else:
            unknown = {}
        for item in rows:
            messages.append(dict(request=item, self_bot_id=ctx.self_bot_id))
        if any(item.get("rollout") for item in rows):
            simulated = {}
            for message in messages:
                item = message["request"]
                changes = simulated.setdefault(item["bot_id"], {})
                item["expected"] = rpc(session, dict(message, op="preview", simulated=changes))
                if item["kind"] == "private_skill":
                    changes[item["skill"]] = item["expected"]["after"]
        else:
            op = "batch_cleanup" if rows[0]["action"] == "cleanup-backups" else "batch_check"
            images = rpc(session, dict(op=op, items=messages))
            fs.require(len(images) == len(rows), "Incomplete preview")
            for item, image in zip(rows, images):
                item["expected"] = image
        for item in rows:
            if unknown:
                item["unregistered_installed"] = unknown[item["bot_id"]]
            if item["action"] != "check" and item.get("skill") in blobs:
                item["payload"] = sources.difference(blobs[item["skill"]], item["expected"]["before"])
                if session:
                    sources.pack(dict(op="apply", request={k: v for k, v in item.items() if k != "payload"},
                                      payload=item["payload"], self_bot_id=ctx.self_bot_id))


def remote_intent(ledger, request, checksum):
    previous = fs.read_json(ledger) if ledger.exists() else None
    if previous and previous.get("remote_intent"):
        previous = previous["verified_swap"]
    if previous:
        fs.validate_manifest(previous)
    recovery = request["action"] in ("rollback", "cleanup-backups")
    fs.require(bool(previous) == recovery, "Unexpected controller ledger")
    if previous:
        fs.require(previous["integrity"] == request["expected"]["integrity"]
                   and all(previous[k] == request[k] for k in ("tx_id", "env_id", "platform", "bot_id", "kind")),
                   "Remote ledger drift")
    intent = {k: request[k] for k in ("tx_id", "env_id", "platform", "bot_id", "kind", "action")}
    intent.update(remote_intent=True, plan_sha256=checksum, previous=previous,
                  skill=request.get("skill"), expected=request["expected"])
    intent["integrity"] = fs.digest(intent)
    fs.atomic_write_json(ledger, intent)
    return intent


def remote_manifest(manifest, intent):
    result = fs.validate_manifest(manifest)
    fs.require(all(result[k] == intent[k] for k in ("tx_id", "env_id", "platform", "bot_id", "kind"))
               and not result["target_self"], "Unexpected remote target")
    expected = intent["previous"] or intent["expected"]
    if result["kind"] == "private_skill":
        fs.require(result["skill"] == (intent["previous"] or intent)["skill"], "Wrong remote skill")
    fs.require(all(result[k] == expected[k] for k in ("before", "after", "live_path"))
               and result["plan_sha256"] == (intent["previous"] or intent)["plan_sha256"],
               "Remote plan drift")
    return result


def reconcile(session, ledger, intent):
    tx = intent["tx_id"]
    fs.require(ledger.stem == tx and intent["integrity"] == fs.digest(
        {k: v for k, v in intent.items() if k != "integrity"}), "Damaged remote intent")
    status = session.tx_status(tx)
    previous = intent["previous"]
    if status.get("missing") and not previous:
        target = {k: intent[k] for k in ("tx_id", "bot_id", "skill", "kind")}
        probe = rpc(session, dict(op="verify_absent", target=target))
        fs.require(status["tx_id"] == tx and probe["live_path"] == intent["expected"]["live_path"]
                   and probe["current"] == intent["expected"]["before"], "Unconfirmed remote absence")
        ledger.unlink()
        return dict(decision="not_applied", tx_id=tx)
    if status.get("missing"):
        fs.require(status["tx_id"] == tx and intent["action"] == "cleanup-backups"
                   and status.get("cleanup") == dict(integrity=previous["integrity"],
                                                     plan_sha256=intent["plan_sha256"]),
                   "Missing remote transaction, inspect host before retry")
        ledger.unlink()
        return dict(decision="cleaned", tx_id=tx)
    result = remote_manifest(status["manifest"], intent)
    if status.get("pending") or status.get("ledger_mismatch") or result["decision"] == "prepared":
        if result["kind"] == "private_skill":
            fs.require("swap" in status, "Unresolved remote swap")
        else:
            fs.require(not status.get("pending") and status["current"] in (result["before"], result["after"]),
                       "Remote third value")
        intent["verified_swap"] = result
        intent.pop("integrity")
        intent["integrity"] = fs.digest(intent)
        fs.atomic_write_json(ledger, intent)
        return result
    if intent["action"] == "cleanup-backups":
        # Cleanup targets the historical backup, even when another Bot now owns the path.
        fs.require(result == previous, "Remote backup manifest changed")
    else:
        wanted = result["after" if result["decision"] == "committed" else "before"]
        fs.require(status["current"] == wanted or (previous and status["current"] == intent["expected"]["live"]),
                   "Remote third value")
    fs.atomic_write_json(ledger, result)
    return result


def preview(ctx, command, opts):
    rescue = command in ("rollback", "cleanup-backups")
    items, blobs, metadata = [], {}, {}
    inventory = {}
    if rescue:
        if command == "cleanup-backups" and "tx_id" not in opts:
            ledger_root = fs.validate_no_link_ancestors(ctx.state_dir / "tx")
            ids = {p.stem for p in ledger_root.glob("*.json")}
            ids.update(p.name for p in fs.backup_root().glob("*"))
            transactions = sorted(ids)
        else:
            fs.require("tx_id" in opts, "Expected --tx-id")
            transactions = state.unique_list(opts["tx_id"].split(","))
        for tx in transactions:
            fs.tx_root(tx)
            ledger = ctx.state_dir / "tx" / (tx + ".json")
            if fs.validate_no_link_ancestors(ledger).exists():
                m = fs.read_json(ledger)
                if m.get("remote_intent"):
                    fs.require(m["tx_id"] == tx and m["env_id"] != "local", "Invalid remote intent")
                    with channel(m["env_id"], m["platform"]) as session:
                        m = reconcile(session, ledger, m)
                    if m["decision"] in ("cleaned", "not_applied"):
                        continue
                    if (command == "rollback" and m["decision"] == "rolled_back"
                            and not fs.read_json(ledger).get("remote_intent")):
                        continue
                fs.validate_manifest(m)
            else:
                m = fs.history(tx)
            fs.require(m["tx_id"] == tx, "Transaction mismatch")
            if m["kind"] == "controller_config":
                if m["config_dir"] != str(ctx.config_dir) and "tx_id" not in opts:
                    continue
                fs.require(m["config_dir"] == str(ctx.config_dir), "Wrong configuration")
            items.append(dict(action=command, tx_id=tx, env_id=m["env_id"], platform=m["platform"],
                              bot_id=m["bot_id"], kind=m["kind"]))
    else:
        state.check_health(ctx)
        patch = fs.loads_strict_json(sys.stdin.read()) if opts.get("patch_stdin") else {}
        fs.require(isinstance(patch, dict), "Expected config patch")
        config = state.configuration(ctx, patch)
        metadata["fingerprint"] = config["fingerprint"]
        metadata["options"] = opts
        if command == "config apply":
            items.append(dict(state.config_request(ctx, config), env_id="local", platform=sys.platform))
            metadata.update({k: config[k] for k in ("scope_boundary_changed", "overrides_shadowed_keys",
                                                    "base", "effective")})
        else:
            settings = config["effective"]
            source = sources.Sources(ctx.state_dir)
            template = None
            if command.startswith("soul") or command == "rollout":
                registry = source.templates(settings)
                if command == "soul validate":
                    return dict(status="valid", templates={k: {p: v for p, v in t.items() if p != "text"}
                                                           for k, t in registry.items()})
                template = registry[opts.get("template", settings["defaultTemplate"])]
            targets = target_list(ctx, settings, opts)
            selector = opts.get("bot", "all")
            if command in ("soul adopt", "soul tag"):
                fs.require(selector != "all" and len(targets) == 1, "Single target required")
            skills = []
            if command.startswith("skills") or command == "rollout":
                requested = opts.get("skill", fs.PACKAGE if opts.get("target_self") else "all")
                if command == "skills uninstall":
                    fs.require(requested != "all", "Explicit skill required")
                    skills = [dict(skill=fs.identifier(requested))]
                else:
                    packages = source.packages(settings, check=command == "skills check")
                    if command == "skills check":
                        for host, platform, bot_id in targets:
                            inventory.setdefault(host, ([], set(packages)))[0].append(bot_id)
                        if not packages and requested == "all":
                            rows = []
                            for host, (bots, _) in inventory.items():
                                platform = next(t[1] for t in targets if t[0] == host)
                                with channel(host, platform) as session:
                                    found = rpc(session, dict(op="inventory", bots=bots))
                                    rows.extend(dict(bot_id=k, env_id=host, unregistered_installed=v)
                                                for k, v in found.items())
                            return dict(status="checked", targets=rows)
                    for name in packages if requested == "all" else state.unique_list(requested.split(",")):
                        info, blobs[name] = packages[name]
                        skills.append(dict(info, skill=name))
            rollout = command == "rollout"
            if rollout:
                fs.require(len({t[0] for t in targets}) == 1, "Rollout requires one host")
                metadata["pause_after_first"] = settings["canary"] and not opts.get("all_at_once", False)
            for host, platform, key in targets:
                fields = dict(opts, bot_id=key, env_id=host, platform=platform, rollout=rollout,
                              action="sync" if rollout else command.split()[1])
                for skill in skills:
                    items.append(dict(fields, **{**skill, "kind": "private_skill"}))
                if template:
                    fs.require(key != ctx.self_bot_id or command == "soul check", "SELF_SOUL_FORBIDDEN")
                    fields.pop("skill", None)
                    items.append(dict(fields, template=template, kind="soul", selector=selector,
                                      single=len(targets) == 1, minimums=settings["minCliVersions"]))
    hosts = {}
    for item in items:
        item.setdefault("tx_id", uuid.uuid4().hex)
        hosts.setdefault(item["env_id"], []).append(item)
    if hosts:
        with ThreadPoolExecutor(max_workers=min(4, len(hosts))) as pool:
            futures = [pool.submit(preview_host, ctx, host, rows, blobs, inventory.get(host))
                       for host, rows in hosts.items()]
            for future in futures:
                future.result()
    if command.endswith(" check"):
        return dict(status="checked", targets=[dict(bot_id=i["bot_id"], env_id=i["env_id"], skill=i.get("skill"),
                                                    unregistered_installed=i.get("unregistered_installed", []),
                                                    **i["expected"]) for i in items])
    if rescue and not items:
        return dict(status="reconciled", targets=[])
    fs.require(items, "Empty plan")
    return state.plan(ctx, command, items, **metadata)


def run_helper(m):
    path = fs.manifest_path(m)
    helper = path.parent / "replace.py"
    fs.require(fs.sha256_bytes(fs.read_bytes(helper)) == m["before"]["files"]["scripts/_replace_self.py"],
               "Helper changed")
    raw = fs.read_bytes(path)
    fs.require(fs.loads_strict_json(raw.decode()) == m, "Prepared manifest drift")
    receipts = {}
    for decision in fs.TERMINAL:
        final = dict(m, decision=decision)
        final.pop("integrity")
        final["integrity"] = fs.digest(final)
        receipts[decision] = fs.digest(final)
    subprocess.run([sys.executable, "-I", "-B", "-S", helper, path, fs.sha256_bytes(raw),
                    json.dumps(receipts)],
                   check=True, cwd=path.parent, close_fds=True)
    result = fs.load_manifest(m["tx_id"])
    fs.require(result["decision"] in fs.TERMINAL and fs.read_json(fs.ledger_path(result)) == result,
               "Unconfirmed self update")
    return result


def apply_item(ctx, session, item, checksum):
    request = dict(item, plan_sha256=checksum)
    message = dict(op="apply", request=request, payload=request.pop("payload", {}),
                   self_bot_id=ctx.self_bot_id)
    tx = request["tx_id"]
    if not session:
        result = rpc(None, dict(message, state_dir=str(ctx.state_dir)))
        if result.get("decision") == "prepared":
            return run_helper(result)
        return result
    ledger = fs.ensure_private_dir(ctx.state_dir / "tx") / (tx + ".json")
    if request["expected"].get("changed") is False:
        return dict(decision="no_change")
    intent = remote_intent(ledger, request, checksum)
    try:
        result = rpc(session, message)
    except Exception:
        result = reconcile(session, ledger, intent)
        fs.require("verified_swap" not in intent, "Remote transaction requires approved recovery")
    wanted = {"rollback": "rolled_back", "cleanup-backups": "cleaned"}.get(request["action"], "committed")
    fs.require(result["decision"] == wanted and result["tx_id"] == tx, "Remote action unresolved")
    if wanted == "cleaned":
        ledger.unlink(missing_ok=True)
    else:
        remote_manifest(result, intent)
        fs.atomic_write_json(ledger, result)
    return result


def execute(ctx, command, path):
    record = state.approved(ctx, command, path)
    if command not in ("rollback", "cleanup-backups"):
        state.check_health(ctx)
        fs.require(state.configuration(ctx)["fingerprint"] == record["fingerprint"], "Configuration drift")
    completed = []
    sessions = {}
    items = record["items"]
    with ExitStack() as stack:
        for index, item in enumerate(items):
            if record.get("pause_after_first") and item["bot_id"] != items[0]["bot_id"]:
                remaining = state.plan(ctx, command, items[index:], fingerprint=record["fingerprint"],
                                       options=record["options"],
                                       pause_after_first=False, parent=record["plan_sha256"])
                return dict(status="canary_verified", completed=completed, remaining=remaining)
            host = item["env_id"]
            try:
                if host not in sessions:
                    sessions[host] = stack.enter_context(channel(host, item["platform"]))
                result = apply_item(ctx, sessions[host], item, record["plan_sha256"])
            except Exception as exc:
                return dict(status="stopped", completed=completed, error=str(exc),
                            unresolved=[row["tx_id"] for row in items[index:]])
            completed.append(dict(tx_id=result.get("tx_id"), bot_id=item["bot_id"],
                                  decision=result["decision"], kind=item["kind"],
                                  global_untouched=result.get("global_untouched")))
            if item.get("target_self") and result["decision"] == "rolled_back":
                return dict(status="rolled_back", completed=completed)
    return dict(status="verified", completed=completed)


def main(argv):
    command, opts, path, config, directory = parse(argv)
    script = Path(__file__).absolute()
    try:
        ctx = state.runtime(script, config, directory)
    except (OSError, ValueError) as exc:
        if command != "setup scan" or not opts.get("local_only") or isinstance(exc, common.FleetIdentityError):
            raise
        mode = "bot" if Path.home() / ".orca/bots" in script.parents else "global"
        location = Path(config or os.getenv("ORCA_BOT_GOV_CONFIG") or "")
        if location.name != "config.json":
            location = location / "config.json"
        return common.build_local_only_payload(package=fs.PACKAGE, install_mode=mode,
            config_path=location, config_state="blocked", blocked_reason=str(exc))
    if path:
        return execute(ctx, command, path)
    if command == "setup scan":
        return setup(ctx, opts)
    return preview(ctx, command, opts)


if __name__ == "__main__":
    try:
        output = main(sys.argv[1:])
    except Exception as error:
        output = dict(status="error", error=f"{type(error).__name__}: {error}")
    print(json.dumps(output, ensure_ascii=False, allow_nan=False))
    raise SystemExit(1 if output.get("status") in ("error", "stopped") else 0)
