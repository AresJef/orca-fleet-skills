"""Manage global skills and safety settings with digest-bound approvals."""
import sys
sys.dont_write_bytecode = True

import argparse
import json
from pathlib import Path

VIRTUAL = hasattr(__loader__, "archive")
if not VIRTUAL:
    sys.path.insert(0, str(Path(__file__).absolute().parent))


def arguments():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("setup-scan", "patrol", "setup-apply", "schedule-apply", "skills-migrate",
                 "skills-apply", "baseline-apply", "rollback"):
        sub = commands.add_parser(name, allow_abbrev=False)
        sub.add_argument("--config-dir")
        sub.add_argument("--state-dir")
        sub.add_argument("--json", action="store_true")
        mode = sub.add_mutually_exclusive_group()
        mode.add_argument("--dry-run", action="store_true")
        if name not in ("setup-scan", "patrol"):
            mode.add_argument("--apply", action="store_true")
            sub.add_argument("--expect-plan-digest")
        if name == "setup-scan":
            scan = sub.add_mutually_exclusive_group()
            scan.add_argument("--local-only", action="store_true")
            scan.add_argument("--survey-stdin", action="store_true")
        elif name == "patrol":
            mode.add_argument("--precheck", action="store_true")
            mode.add_argument("--mark-reported", action="store_true")
            for key in ("run-id", "binding-id", "expect-scope-sha", "expected-mode"):
                sub.add_argument("--" + key)
        elif name == "setup-apply":
            data = sub.add_mutually_exclusive_group()
            data.add_argument("--answers-file")
            data.add_argument("--patch-stdin", action="store_true")
        elif name == "schedule-apply":
            for key in ("provider", "workspace", "repo", "project", "host", "bot", "bot-id",
                        "project-id", "execution-target-id"):
                sub.add_argument("--" + key)
            sub.add_argument("--name", default="Fleet patrol")
            sub.add_argument("--rrule", default="FREQ=DAILY;BYHOUR=10;BYMINUTE=0")
            sub.add_argument("--timezone", default="UTC")
            sub.add_argument("--enable-after-verify", action="store_true")
        elif name == "skills-migrate":
            sub.add_argument("--stage", type=int, choices=(1, 2), required=True)
            sub.add_argument("--answers-file")
        elif name == "rollback":
            sub.add_argument("--tx-id", required=True)
    return parser.parse_args()


def main():
    batch = VIRTUAL and sys.argv[1:] == ["batch"]
    args = None if batch else arguments()
    from _fleet_ops import state_tx as tx
    from _shared import _fleet_fs as fs, _fleet_common as common
    from _fleet_ops import patrol_setup as ops
    if batch:
        ctx = tx.context(argparse.Namespace(config_dir=None, state_dir=None), None, True)
        return 0, ops.batch(ctx, fs.loads_strict_json(sys.stdin.read()))
    try:
        try:
            ctx = tx.context(args, Path(__file__).absolute(), VIRTUAL)
        except (OSError, ValueError) as exc:
            if args.command != "setup-scan" or not args.local_only or isinstance(exc, common.FleetIdentityError):
                raise
            import os
            from types import SimpleNamespace
            directory = args.config_dir or os.getenv("ORCA_FLEET_OPS_CONFIG_DIR")
            script = Path(__file__).absolute()
            bots = Path.home() / ".orca/bots"
            mode = "bot" if bots in script.parents else "global"
            context = SimpleNamespace(install_mode=mode, config_location=Path(directory or "") / "config.json")
            return 0, ops.local_only(context, exc)
        if args.command == "setup-scan":
            if args.local_only:
                return 0, ops.local_only(ctx)
            base, _, config = tx.configuration(ctx)
            survey = common.validate_survey_projection(fs.loads_strict_json(sys.stdin.read())) if args.survey_stdin else None
            report = ops.survey_fleet(ctx, config or ops.catalog("config.example"), True, survey)
            report.update(config_state="ready" if base else "absent", migration=(base or {}).get("migration"))
            return int(bool(report["gaps"])), report
        if args.command == "patrol":
            config = tx.configuration(ctx)[2]
            if not config:
                raise ValueError("No configuration")
            ops.validate_catalogs(config)
            return ops.patrol(ctx, args, config)
        draft = None
        if getattr(args, "answers_file", None):
            draft = fs.read_strict_json(tx.public_path(Path(args.answers_file).absolute()), require_single_link=True)
        elif getattr(args, "patch_stdin", False):
            draft = fs.loads_strict_json(sys.stdin.read())
        return tx.run_gated_write(ctx, args, lambda: ops.build_plan(ctx, args, draft))
    except tx.RecoveryRequired as exc:
        return 3, dict(status="recovery_required", error=str(exc))
    except Exception as exc:
        if args.command in ("setup-scan", "patrol"):
            return 1, dict(status="incomplete", error=str(exc))
        return 2, dict(status="blocked", error=str(exc))


if __name__ == "__main__":
    try:
        code, result = main()
        print(json.dumps(result, allow_nan=False))
    except Exception as error:
        print(json.dumps(dict(status="incomplete", error=str(error))))
        code = 1
    sys.exit(code)
