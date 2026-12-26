"""CLI and fail-loud parent process for scheduled backup."""
import sys
sys.dont_write_bytecode = True

import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
import uuid

WORK_SECONDS = 240
SELF_CLEANUP = 8
PARENT_CLEANUP = 15


def parse(argv):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    def paths(command):
        command.add_argument("--config-dir", default=argparse.SUPPRESS)
        command.add_argument("--state-dir", default=argparse.SUPPRESS)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    paths(parser)
    subs = parser.add_subparsers(dest="command", required=True)
    for name in ("discover", "status", "setup-apply", "backup", "schedule", "precheck"):
        cmd = subs.add_parser(name, allow_abbrev=False)
        paths(cmd)
        if name in ("backup", "schedule", "setup-apply"):
            mode = cmd.add_mutually_exclusive_group()
            mode.add_argument("--apply", action="store_true")
            mode.add_argument("--dry-run", action="store_true")
            cmd.add_argument("--expect-plan-sha")
        if name in ("backup", "precheck", "schedule"):
            cmd.add_argument("--catchup-only", action="store_true")
        if name == "discover":
            cmd.add_argument("--local-only", action="store_true")
            cmd.add_argument("--survey-stdin", action="store_true")
        elif name == "setup-apply":
            source = cmd.add_mutually_exclusive_group(required=True)
            source.add_argument("--patch-stdin", action="store_true")
            source.add_argument("--answers-file")
        elif name == "backup":
            cmd.add_argument("--hosts", nargs="+")
            cmd.add_argument("--claim-writer", action="store_true")
            cmd.add_argument("--claim-slug", action="append", default=[])
        elif name == "schedule":
            for option in ("bot", "bot-id", "provider", "workspace", "repo", "project", "host",
                           "timezone", "name", "rrule"):
                cmd.add_argument("--" + option)
            cmd.add_argument("--enable-after-verify", action="store_true")
        elif name == "precheck":
            cmd.add_argument("--binding-id")
            cmd.add_argument("--expect-scope-sha")
            cmd.add_argument("--expected-mode")
            cmd.add_argument("--internal-precheck-worker", action="store_true", help=argparse.SUPPRESS)
            cmd.add_argument("--run-id", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    for field in ("config_dir", "state_dir"):
        if not hasattr(args, field):
            setattr(args, field, None)
    args.budgets = (WORK_SECONDS, SELF_CLEANUP, PARENT_CLEANUP)
    return args


def cleanup(active, deadline):
    if not active.exists():
        return True
    import restore_bot as fs
    from _shared._orca_remote import run_orca_routed
    handles = fs.read_strict_json(active, require_single_link=True)
    def run(host, *args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        return run_orca_routed(["terminal", *args], environment=host, timeout=remaining)
    clean = True
    for host, handle in handles:
        if not host or not handle or host == "local":
            return False
        try:
            run(host, "close", "--terminal", handle)
        except Exception:
            pass
        try:
            result = run(host, "list")
            if (result.get("truncated") or result.get("limited")
                    or any(row["handle"] == handle for row in result["terminals"])):
                clean = False
        except Exception:
            clean = False
    if clean:
        active.unlink()
    return clean


def supervise(args, argv):
    run_id = uuid.uuid4().hex
    start = time.monotonic()
    deadline = start + WORK_SECONDS + SELF_CLEANUP + PARENT_CLEANUP
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    child = subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).absolute()), *argv,
                              "--internal-precheck-worker", "--run-id", run_id], creationflags=flags,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    timed_out = False
    try:
        output, _ = child.communicate(timeout=max(0, start + WORK_SECONDS - time.monotonic()))
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            child.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
            output, _ = child.communicate(timeout=SELF_CLEANUP)
        except (OSError, subprocess.TimeoutExpired):
            child.kill()
            output, _ = child.communicate(timeout=2)
    from _obb import config
    import restore_bot as fs
    ctx = config.context(args)
    try:
        receipt = fs.read_strict_json(ctx.state_dir / "precheck-runs" / (run_id + ".json"),
                                      require_single_link=True)
    except FileNotFoundError:
        code = "PRECHECK_TIMEOUT" if timed_out else "PRECHECK_FAILED"
        if not timed_out and child.returncode:
            try:
                result = fs.loads_strict_json(output.decode("utf-8"))
                error = result.get("error") if isinstance(result, dict) else None
                if isinstance(error, str) and re.fullmatch("[A-Z][A-Z0-9_]+", error):
                    code = error
            except ValueError:
                pass
        args.precheck_error = code
        return 1
    state = fs.canonical_no_link_path(receipt["last_run_path"]).parent
    fs.require(state.parent == ctx.state_dir / "roots" and receipt["run_id"] == run_id
               and receipt["last_run_path"] == str(state / "last-run.json"), "INVALID_RUN_PATH")
    active = fs.validate_no_link_ancestors(state / "active-sessions" / (run_id + ".json"))
    clean = cleanup(active, deadline)
    if child.returncode == 42 and clean and not timed_out and time.monotonic() < deadline:
        last = fs.read_strict_json(state / "last-run.json", require_single_link=True)["last_run"]
        if (last["run_id"] == run_id and last["finished_at"] and last["ok"] is True
                and last["alerts"] == [] and last["verified_clean"] is True):
            return 42
    return 1


def main(argv):
    args = parse(argv)
    sys.path.insert(0, str(Path(__file__).absolute().parent))
    if args.command == "precheck":
        if not all((args.binding_id, args.expect_scope_sha, args.expected_mode)):
            print(json.dumps(dict(error="BINDING_REQUIRED")))
            return 1
        if not args.internal_precheck_worker:
            if args.run_id:
                return 1
            result = supervise(args, argv)
            summary = dict(verified=result == 42)
            if hasattr(args, "precheck_error"):
                summary["error"] = args.precheck_error
            print(json.dumps(summary))
            return result
        if uuid.UUID(args.run_id).hex != args.run_id:
            return 1
        def stop(*_):
            raise SystemExit(1)
        signal.signal(signal.SIGBREAK if os.name == "nt" else signal.SIGTERM, stop)
    from _obb import engine
    code, result = engine.main(args)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return code


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as error:
        message = "RUN_LOCK_BUSY" if isinstance(error, BlockingIOError) else str(error)
        if not message.replace("_", "").isupper() or not message.replace("_", "").isalnum():
            message = type(error).__name__
        print(json.dumps(dict(error=message)))
        sys.exit(2 if message in ("PLAN_CHANGED", "WRITER_CONFLICT", "SLUG_CONFLICT") else 1)
