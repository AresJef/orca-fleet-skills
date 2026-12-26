"""Build and verify local prechecks. Only code 42 suppresses a scheduled wake."""
import base64
from dataclasses import dataclass
import hashlib
import json
import os
import re
import shlex
import subprocess


@dataclass(frozen=True)
class PackageScheduleSpec:
    package: str
    work_soft_limit: int
    self_cleanup: int
    supervisor_cleanup_sec: int
    margin: int
    outer_hard_limit: int
    precheck_timeout: int

    def __post_init__(self):
        if self.package not in ("ops", "backup"):
            raise ValueError("Invalid package")
        if (self.package == "ops") != (self.supervisor_cleanup_sec == 0):
            raise ValueError("Invalid supervisor cleanup budget")
        parts = (self.work_soft_limit, self.self_cleanup, self.supervisor_cleanup_sec, self.margin)
        if min(parts) < 0 or not sum(parts) < self.outer_hard_limit < self.precheck_timeout:
            raise ValueError("Invalid precheck time budget")

    @property
    def subcmd(self):
        return "patrol --precheck" if self.package == "ops" else "precheck"


def compute_scope_sha(*, canonical_python, canonical_script, config_dir, state_dir, lock_root,
                      installer_scope, expected_mode, writer_identity=None, canonical_backup_root=None):
    fields = locals().copy()
    if expected_mode not in ("global", "bot"):
        raise ValueError("Invalid mode")
    if writer_identity is None and canonical_backup_root is None:
        del fields["writer_identity"], fields["canonical_backup_root"]
    elif not writer_identity or writer_identity == "local" or not canonical_backup_root:
        raise ValueError("Backup requires a persistent writer and root")
    payload = {k: os.fspath(v) if isinstance(v, os.PathLike) else v for k, v in fields.items()}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


_PS = "powershell.exe -NoProfile -NonInteractive -EncodedCommand "


def build_rt06_wrapper(*, python_exe, script_path, subcmd, binding_id, scope_sha,
                       expected_mode, extra_flags=(), shell=None):
    shell = shell or ("powershell" if os.name == "nt" else "sh")
    values = [str(python_exe), str(script_path), binding_id, scope_sha, expected_mode, *extra_flags]
    if (subcmd not in ("patrol --precheck", "precheck") or expected_mode not in ("bot", "global")
            or not re.fullmatch(r"[a-f0-9]{64}", scope_sha) or not binding_id
            or any("\0" in v or v.startswith("--claim-") for v in values)
            or any(v.split("=")[0] in ("--binding-id", "--expect-scope-sha", "--expected-mode")
                   for v in extra_flags)):
        raise ValueError("Unsafe schedule binding")
    flags = "--binding-id {} --expect-scope-sha {} --expected-mode {}"
    if shell == "sh":
        args = flags.format('"$3"', '"$4"', '"$5"')
        body = f'"$1" -B "$2" {subcmd} {args}; rc=$?; [ "$rc" -eq 42 ] && exit 1 || exit 0'
        if extra_flags:
            body = 'py=$1; script=$2; id=$3; sha=$4; mode=$5; shift 5; ' + (
                f'"$py" -B "$script" {subcmd} ' + flags.format('"$id"', '"$sha"', '"$mode"')
                + ' "$@"; rc=$?; [ "$rc" -eq 42 ] && exit 1 || exit 0')
        return shlex.join(["sh", "-c", body, "_", *values])
    if shell != "powershell":
        raise ValueError("Unknown shell")
    encoded = [base64.b64encode(v.encode()).decode() for v in values]
    names = ["py", "script", "id", "sha", "mode"] + [f"f{i}" for i in range(len(extra_flags))]
    assignments = "".join(f"${k}=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{v}'));"
                          for k, v in zip(names, encoded))
    args = flags.format("$id", "$sha", "$mode") + "".join(" $" + k for k in names[5:])
    command = ("$global:LASTEXITCODE = $null; try { " + assignments +
               f"& $py -B $script {subcmd} {args}; $rc = $LASTEXITCODE" +
               " } catch { $rc = 1 }; if ($rc -eq 42) { exit 1 }; exit 0")
    return _PS + base64.b64encode(command.encode("utf-16le")).decode()


def decode_rt06_wrapper(command_str):
    if command_str.startswith(_PS):
        shell = "powershell"
        body = base64.b64decode(command_str[len(_PS):], validate=True).decode("utf-16le")
        values = [base64.b64decode(value, validate=True).decode()
                  for value in re.findall(r"FromBase64String\('([^']*)'\)", body)]
    else:
        shell = "sh"
        tokens = shlex.split(command_str)
        if len(tokens) < 9:
            raise ValueError("Incomplete precheck")
        body, values = tokens[2], tokens[4:]
    subcmd = "patrol --precheck" if "patrol --precheck" in body else "precheck"
    python, script, binding, scope, mode, *extra = values
    fields = dict(shell=shell, python_exe=python, script_path=script, subcmd=subcmd,
                  binding_id=binding, scope_sha=scope, expected_mode=mode, extra_flags=extra)
    if build_rt06_wrapper(**fields) != command_str:
        raise ValueError("Unrecognized or modified precheck")
    return fields


def _cli(run, *args):
    return run(["automations", *args], environment="local")


def inspect_schedules(run):
    result = _cli(run, "list")
    if result.get("truncated") or result.get("orphanCount"):
        raise ValueError("Incomplete automation inventory")
    schedules = []
    for item in result["automations"]:
        row = _cli(run, "show", item["id"])["automation"]
        if row["id"] != item["id"]:
            raise ValueError("Mismatched automation")
        command = (row.get("precheck") or {}).get("command")
        try:
            decoded = decode_rt06_wrapper(command) if command else None
        except (ValueError, TypeError):
            decoded = None
        schedules.append(dict(automation=row, decoded=decoded))
    return schedules


def _target(mode, bot, bot_id, provider, workspace, repo, project, host, target_fields):
    if mode == "bot":
        if not bot or not bot_id or any((provider, workspace, repo, project, host)):
            raise ValueError("Bot name and resolved id required without global options")
        return ["--bot", bot, "--runs-in", "new", "--results-to", "chat"], {
            "bot": {"botId": bot_id, "runsIn": "new", "resultsTo": "chat"}}
    if (bot or bot_id or not provider or sum(map(bool, (workspace, repo, project))) != 1
            or (host and not project)):
        raise ValueError("Provider and exactly one global target required")
    args = ["--provider", provider]
    expected = {"agentId": provider, "workspaceMode": "existing" if workspace else "new_per_run"}
    for key, value in (("workspace", workspace), ("repo", repo), ("project", project), ("host", host)):
        if value:
            args.extend(["--" + key, value])
    if workspace:
        expected["workspaceId"] = workspace.removeprefix("id:")
    elif not target_fields or not target_fields.get("projectId") or not target_fields.get("executionTargetId"):
        raise ValueError("Resolve project and execution target before creating")
    if target_fields:
        if target_fields.keys() - {"projectId", "workspaceId", "executionTargetType", "executionTargetId"}:
            raise ValueError("Unexpected target field")
        expected.update(target_fields)
    return args, expected


def create_and_verify_schedule(run, *, spec, command, name, prompt, rrule, timezone,
                               bot=None, bot_id=None, provider=None, workspace=None,
                               repo=None, project=None, host=None, target_fields=None,
                               enable_after_verify=False):
    """run is run_orca_routed. Call after verifying the approved inventory and plan."""
    decoded = decode_rt06_wrapper(command)
    if decoded["subcmd"] != spec.subcmd or type(enable_after_verify) is not bool:
        raise ValueError("Invalid schedule plan")
    options, target = _target(decoded["expected_mode"], bot, bot_id, provider, workspace,
                              repo, project, host, target_fields)
    expected = dict(name=name, prompt=prompt, rrule=rrule, timezone=timezone, **target,
                    precheck={"command": command, "timeoutSeconds": spec.precheck_timeout})
    errors = (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
    identifier = None

    def verified(enabled):
        row = _cli(run, "show", identifier)["automation"]
        if row["id"] != identifier or row["enabled"] is not enabled:
            return False
        if provider and row.get("bot"):
            return False
        return (all(row.get(k) == v for k, v in expected.items())
                and decode_rt06_wrapper(row["precheck"]["command"]) == decoded)

    def receipt(status):
        return dict(id=identifier, status=status)

    try:
        result = _cli(run, "create", "--disabled", "--name", name, "--prompt", prompt,
                      "--trigger", rrule, "--timezone", timezone, "--precheck", command,
                      "--precheck-timeout", str(spec.precheck_timeout), *options)
        identifier = result["automation"]["id"]
        if not isinstance(identifier, str) or not identifier or not verified(False):
            return receipt("outcome_unknown")
        if enable_after_verify is not True:
            return receipt("disabled_verified")
    except errors:
        return receipt("outcome_unknown")
    try:
        _cli(run, "edit", identifier, "--enabled")
        if verified(True):
            return receipt("enabled_verified")
    except errors:
        pass
    try:
        _cli(run, "edit", identifier, "--disabled")
    except errors:
        pass
    try:
        if verified(False):
            return receipt("disabled_reverted")
    except errors:
        pass
    return receipt("outcome_unknown")
