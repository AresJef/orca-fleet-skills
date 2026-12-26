"""Build and verify local prechecks. Only code 42 suppresses a scheduled wake."""
import base64
from dataclasses import dataclass
import hashlib
import json
import os
import re
import shlex
import subprocess
import zlib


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
        if any(type(value) is not int for value in (self.outer_hard_limit, self.precheck_timeout)):
            raise ValueError("Hard limits must be integer seconds")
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


# Both shells use the selected Python to supervise the precheck. On Windows
# the gate cannot launch the script until it belongs to the private job.
_SUPERVISOR = r"""
import base64, json, os, signal, subprocess, sys, time
started = time.monotonic()
plan = json.loads(base64.b64decode(sys.argv[1]))
deadline = started + plan["outer_hard_limit"]
args = [plan["python_exe"], "-B", plan["script_path"], *plan["subcmd"].split(),
        "--binding-id", plan["binding_id"], "--expect-scope-sha", plan["scope_sha"],
        "--expected-mode", plan["expected_mode"], *plan["extra_flags"]]
windows = os.name == "nt"
if windows:
    import ctypes
    kernel = ctypes.windll.kernel32
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))
    if not job:
        raise ctypes.WinError()
    gate = ("import subprocess,sys; sys.exit(subprocess.call(sys.argv[1:]) "
            "if sys.stdin.buffer.read(1)==b'1' else 1)")
    child = subprocess.Popen([sys.executable, "-I", "-B", "-S", "-c", gate, *args],
                             stdin=subprocess.PIPE)
else:
    child = subprocess.Popen(args, start_new_session=True)
try:
    if windows:
        if not kernel.AssignProcessToJobObject(job, ctypes.c_void_p(int(child._handle))):
            raise ctypes.WinError()
        child.stdin.write(b"1")
        child.stdin.close()
    rc = child.wait(timeout=max(0, deadline - time.monotonic()))
    if rc == 42 and time.monotonic() <= deadline:
        sys.exit(42)
except subprocess.TimeoutExpired:
    pass
finally:
    try:
        if windows:
            kernel.TerminateJobObject(job, 1)
            kernel.CloseHandle(job)
        elif child.returncode is None:
            os.killpg(child.pid, signal.SIGKILL)
    finally:
        if child.returncode is None:
            child.kill()
            child.wait(timeout=0.5)
"""


def build_rt06_wrapper(*, python_exe, script_path, subcmd, binding_id, scope_sha,
                       expected_mode, outer_hard_limit, extra_flags=(), shell=None):
    shell = shell or ("powershell" if os.name == "nt" else "sh")
    values = [str(python_exe), str(script_path), binding_id, scope_sha, expected_mode, *extra_flags]
    if (subcmd not in ("patrol --precheck", "precheck") or expected_mode not in ("bot", "global")
            or type(outer_hard_limit) is not int or outer_hard_limit <= 0
            or not re.fullmatch(r"[a-f0-9]{64}", scope_sha) or not binding_id
            or any("\0" in v or v.startswith("--claim-") for v in values)
            or any(v.split("=")[0] in ("--binding-id", "--expect-scope-sha", "--expected-mode")
                   for v in extra_flags)):
        raise ValueError("Unsafe schedule binding")
    plan = dict(python_exe=str(python_exe), script_path=str(script_path), subcmd=subcmd,
                binding_id=binding_id, scope_sha=scope_sha, expected_mode=expected_mode,
                outer_hard_limit=outer_hard_limit, extra_flags=list(extra_flags))
    payload = base64.b64encode(json.dumps(plan, ensure_ascii=False).encode()).decode()
    if shell == "sh":
        body = '"$1" -I -B -S -c "$2" "$3"; rc=$?; [ "$rc" -eq 42 ] && exit 1 || exit 0'
        return shlex.join(["sh", "-c", body, "_", str(python_exe), _SUPERVISOR, payload])
    if shell != "powershell":
        raise ValueError("Unknown shell")
    executable = base64.b64encode(str(python_exe).encode()).decode()
    # Avoid PowerShell's native argument quoting of embedded double quotes.
    source = base64.b64encode(zlib.compress(_SUPERVISOR.encode())).decode()
    command = ("$global:LASTEXITCODE = $null; try { "
               f"$py=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{executable}')); "
               f"$plan='{payload}'; & $py -I -B -S -c \"import base64,zlib;exec(zlib.decompress(base64.b64decode('{source}')))\" "
               "$plan; $rc = $LASTEXITCODE } catch { $rc = 1 }; if ($rc -eq 42) { exit 1 }; exit 0")
    return _PS + base64.b64encode(command.encode("utf-16le")).decode()


def decode_rt06_wrapper(command_str):
    if command_str.startswith(_PS):
        shell = "powershell"
        body = base64.b64decode(command_str[len(_PS):], validate=True).decode("utf-16le")
        match = re.search(r"\$plan='([^']+)'", body)
        if not match:
            raise ValueError("Missing execution plan")
        payload = match[1]
    else:
        shell = "sh"
        tokens = shlex.split(command_str)
        if len(tokens) != 7:
            raise ValueError("Incomplete precheck")
        payload = tokens[-1]
    fields = json.loads(base64.b64decode(payload, validate=True))
    if not isinstance(fields, dict) or "shell" in fields:
        raise ValueError("Invalid execution plan")
    fields["shell"] = shell
    try:
        if build_rt06_wrapper(**fields) != command_str:
            raise ValueError("Unrecognized or modified precheck")
    except TypeError as exc:
        raise ValueError("Invalid execution plan") from exc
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
    """Pass run_orca_routed after verifying the approved inventory and plan.

    Include resolved project and execution IDs in target_fields when known.
    Pin all other target fields from the disabled read before any edit.
    """
    decoded = decode_rt06_wrapper(command)
    if (decoded["subcmd"] != spec.subcmd or type(enable_after_verify) is not bool
            or decoded["outer_hard_limit"] != spec.outer_hard_limit):
        raise ValueError("Invalid schedule plan")
    options, target = _target(decoded["expected_mode"], bot, bot_id, provider, workspace,
                              repo, project, host, target_fields)
    expected = dict(name=name, prompt=prompt, rrule=rrule, timezone=timezone, **target,
                    precheck={"command": command, "timeoutSeconds": spec.precheck_timeout})
    errors = (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
    identifier = None

    def read():
        result = _cli(run, "show", identifier)
        return result.get("automation") if isinstance(result, dict) else None

    def same_source(row):
        if not isinstance(row, dict) or row.get("id") != identifier:
            return False
        precheck = row.get("precheck")
        if not isinstance(precheck, dict) or precheck.get("command") != command:
            return False
        return all(row.get(key) == value for key, value in ownership.items())

    def verified(row, enabled):
        return (same_source(row) and row.get("enabled") is enabled
                and all(row.get(k) == v for k, v in expected.items()))

    ownership = dict(target)
    if provider:
        ownership["bot"] = None

    def receipt(status):
        return dict(id=identifier, status=status)

    try:
        result = _cli(run, "create", "--disabled", "--name", name, "--prompt", prompt,
                      "--trigger", rrule, "--timezone", timezone, "--precheck", command,
                      "--precheck-timeout", str(spec.precheck_timeout), *options)
        identifier = result["automation"]["id"]
        if not isinstance(identifier, str) or not identifier:
            return receipt("outcome_unknown")
        original = read()
        if not verified(original, False):
            return receipt("outcome_unknown")
        for key in ("projectId", "executionTargetType", "executionTargetId",
                    "workspaceId", "workspaceMode", "agentId", "bot"):
            ownership[key] = original.get(key)
        if enable_after_verify is not True:
            return receipt("disabled_verified")
    except errors:
        return receipt("outcome_unknown")
    try:
        _cli(run, "edit", identifier, "--enabled")
    except errors:
        # An edit may have taken effect even when its receipt was lost.
        pass
    for attempt in range(2):
        try:
            current = read()
        except errors:
            # Only two unreadable responses allow the approved blind fallback.
            continue
        if not same_source(current):
            return receipt("outcome_unknown")
        if attempt == 0 and verified(current, True):
            return receipt("enabled_verified")
        break
    try:
        _cli(run, "edit", identifier, "--disabled")
    except errors:
        pass
    try:
        final = read()
        if same_source(final) and final.get("enabled") is False:
            return receipt("disabled_reverted")
    except errors:
        pass
    return receipt("outcome_unknown")
