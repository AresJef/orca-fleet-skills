"""Synchronize standalone package copies. CI runs --check without filters."""
import argparse
import difflib
from hashlib import sha256
from itertools import islice
import json
from pathlib import Path
import stat

OPS, GOV, BACKUP = "orca-fleet-ops", "orca-bot-governance", "orca-bot-backup"
FS, REMOTE = "_fleet_fs.py", "_orca_remote.py"
BASE = ("_fleet_common.py", REMOTE)
COPIES = {OPS: (*BASE, FS, "_rt06.py"), GOV: BASE, BACKUP: (*BASE, "_rt06.py")}
MANAGED = {name.casefold() for names in COPIES.values() for name in names}
DOCS = {OPS: "setup-wizard.md", GOV: "setup-and-config.md", BACKUP: "setup-and-schedule.md"}
FULL, FRONT, CLI, DOC = "FLEET_FS_FULL", "FLEET_FS_FRONT", "ORCA_CLI_MIN", "FIRST_RUN_MD"
CORE, SCHEDULE = "FIRST_RUN_CORE", "FIRST_RUN_SCHEDULE"
EMBEDS = {GOV: {"_target_ops.py": (FULL,), "_replace_self.py": (FRONT,)},
          BACKUP: {"restore_bot.py": (FULL, CLI), "_obb/probe.py": (FRONT,)}}


def guard(path):
    if ".." in path.parts:
        raise ValueError(f"Parent traversal: {path}")
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                or getattr(info, "st_reparse_tag", 0)):
            raise ValueError(f"Link or reparse point: {part}")


def read(path, optional=False):
    guard(path)
    if optional and not path.exists():
        return None
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"Expected single-link regular file: {path}")
    return path.read_bytes()


def markers(key):
    template = "<!-- {} -->" if key in (DOC, CORE, SCHEDULE) else "# {}"
    return tuple(template.format(f"<<<ORCA_FLEET_MANAGED:{key}_{end}>>>").encode()
                 for end in ("START", "END"))


def span(data, key, path):
    start, end = markers(key)
    if key in (DOC, CORE, SCHEDULE) and data.count(b"ORCA_FLEET_MANAGED") != 2:
        raise ValueError(f"Unexpected managed markers {key}: {path}")
    lines = data.split(b"\n")
    if (data.count(start) != 1 or data.count(end) != 1 or start not in lines
            or end not in lines or lines.index(start) >= lines.index(end)):
        raise ValueError(f"Invalid markers {key}: {path}")
    return data.index(start), data.index(end) + len(end)


def fragment(root, key):
    sources = {FULL: FS, FRONT: FS, CLI: REMOTE, DOC: "first-run.md", CORE: "first-run.md"}
    path = root / "shared" / sources[key]
    data = read(path)
    if b"\r" in data:
        raise ValueError(f"CRLF or CR: {path}")
    if key in (FRONT, CLI):
        start, stop = span(data, key, path)
        return data[start:stop]
    start, end = markers(key)
    if start in data or end in data or not data.endswith(b"\n"):
        raise ValueError(f"Conflicting markers or missing final LF: {path}")
    if key in (DOC, CORE):
        left, right = span(data, SCHEDULE, path)
        if key == CORE:
            data = data[:left].rstrip(b"\n") + b"\n\n" + data[right:].lstrip(b"\n")
            data = data.rstrip(b"\n") + b"\n"
        else:
            for marker in markers(SCHEDULE):
                data = data.replace(marker + b"\n", b"")
    return start + b"\n" + data + end


def embedded(root, path, keys, data):
    regions = sorted((*span(data, key, path), key) for key in keys)
    if FULL in keys and any(mark in data for mark in markers(FRONT)):
        left, right = span(data, FRONT, path)
        begin, end = span(data, FULL, path)
        if not begin < left < right < end:
            raise ValueError(f"Misplaced front markers: {path}")
    boundary = len(data)
    for start, stop, key in reversed(regions):
        if stop > boundary:
            raise ValueError(f"Overlapping markers: {path}")
        data = data[:start] + fragment(root, key) + data[stop:]
        boundary = start
    return data


def inspect(root, pkg, skip_docs, changes, errors):
    package = root / "skills" / pkg
    scripts = package / "scripts"
    folder = scripts / "_shared"
    guard(folder)
    names = (*COPIES[pkg], "__init__.py")
    targets = {folder / name: () for name in names}
    pending = [scripts] if scripts.exists() else []
    while pending:
        for item in pending.pop().iterdir():
            guard(item)
            if item.is_dir():
                pending.append(item)
            elif item.suffix.lower() == ".py":
                parts = item.relative_to(scripts).parts
                if parts[0] == "_shared" and len(parts) == 2 and item.name in names:
                    continue
                if parts[0].casefold() == "_shared" or item.name.casefold() in MANAGED:
                    errors.append(f"Unexpected shared entry: {item}")
    targets.update({scripts / file: keys for file, keys in EMBEDS.get(pkg, {}).items()})
    if not skip_docs:
        targets[package / "references" / DOCS[pkg]] = (CORE,) if pkg == GOV else (DOC,)
    for path, keys in targets.items():
        try:
            actual = read(path, optional=not keys)
            if keys:
                expected = embedded(root, path, keys, actual)
            else:
                expected = b"" if path.name == "__init__.py" else read(root / "shared" / path.name)
            if b"\r" in expected or b"\r" in (actual or b""):
                errors.append(f"CRLF or CR in source or target: {path}")
            if actual is None or sha256(expected).digest() != sha256(actual).digest():
                changes[path] = expected, actual
        except (ValueError, OSError) as exc:
            errors.append(str(exc))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--sync", action="store_true")
    action.add_argument("--check", action="store_true")
    for flag in ("--skip-docs", "--dry-run", "--json"):
        parser.add_argument(flag, action="store_true")
    parser.add_argument("--root", type=Path, default=Path(__file__).absolute().parents[1])
    parser.add_argument("--pkg", choices=COPIES, action="append")
    args = parser.parse_args()
    if args.check and args.dry_run:
        parser.error("--dry-run requires --sync")
    changes, errors, reports = {}, [], []
    for pkg in dict.fromkeys(args.pkg or COPIES):
        try:
            inspect(args.root.absolute(), pkg, args.skip_docs, changes, errors)
        except (ValueError, OSError) as exc:
            errors.append(str(exc))
    write = args.sync and not args.dry_run and not errors
    for path, (expected, actual) in changes.items():
        diff = difflib.unified_diff((actual or b"").decode(errors="replace").splitlines(),
                                    expected.decode(errors="replace").splitlines(),
                                    "actual", "expected", lineterm="")
        lines = list(islice(diff, 40))
        if actual is not None and not lines:
            lines = ["Line endings or final newline differ." if actual.splitlines() == expected.splitlines()
                     else "Raw bytes differ despite identical decoded text."]
        reports.append(dict(path=str(path), expected=sha256(expected).hexdigest(),
                            actual="missing" if actual is None else sha256(actual).hexdigest(),
                            diff=lines))
        if write:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(expected)
            except OSError as exc:
                errors.append(str(exc))
    ok = not errors and not (args.check and changes)
    if args.json:
        print(json.dumps(dict(ok=ok, errors=errors, changes=reports)))
    else:
        for row in reports:
            print("{path} expected={expected} actual={actual}".format(**row))
            print(*row["diff"], sep="\n")
        for error in errors:
            print(error)
    return int(not ok)


if __name__ == "__main__":
    raise SystemExit(main())
