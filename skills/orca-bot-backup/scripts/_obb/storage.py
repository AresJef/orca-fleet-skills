"""Root-locked snapshot publication and replay of an interrupted commit."""
import io
import json
import os
from pathlib import Path
import re
import tarfile
import time
import uuid

import restore_bot as fs
from _obb import config
from _shared._fleet_common import compute_plan_sha256

README = b"""# Orca Bot Backup

This folder contains private plaintext files.
Keep access restricted to trusted users.

## Contents

- status.json records ownership and snapshot hashes.
- latest contains a verified mirror for each bot.
- snapshots contains compressed archives.
- tools contains the standalone recovery script.

## Recovery

Use a trusted copy of Python 3.9 or newer.
Verify the script against a trusted digest before running it.
Run python -I -B tools/restore_bot.py --help for options.
Select a source archive or a latest bot folder.
Choose an existing parent for the target directory.
Review the dry run before applying its plan digest.
Use --force only after inspecting existing files.
Managed bot metadata remains untouched.

Keep the original archive until recovery is verified.
Do not edit the status table or rename snapshots.
"""


def slug_ok(slug):
    fs.require(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", slug), "INVALID_SLUG")
    fs.validate_portable_relpath(slug)


def snapshot_path(root, snap):
    fs.require(re.fullmatch(r"[a-f0-9]{32}\.tar\.gz", snap["name"])
               and re.fullmatch("[a-f0-9]{64}", snap["sha256"])
               and type(snap["created_at"]) in (int, float), "INVALID_SNAPSHOT")
    return fs.validate_no_link_ancestors(root / "snapshots" / snap["name"])


def verified(root, snap):
    path = snapshot_path(root, snap)
    fs.ensure_single_hardlink(path)
    fs.require(fs.sha256_file(path) == snap["sha256"], "ARCHIVE_CHANGED")
    return path


def inspect(root, writer, pending=None):
    if root.exists():
        fs.check_root(root)
    table = config.optional(root / "status.json")
    if table is None:
        if any((root / name).exists() for name in fs.CLAIMED_ROOT_ASSETS):
            raise ValueError("MISSING_STATUS_TABLE")
        return "empty", dict(schemaVersion=2, writer_identity=writer, bots={}, hosts={},
                             conflictSuffixes=list(fs.CONFLICT_SUFFIXES))
    fs.require(type(table["schemaVersion"]) is int and table["schemaVersion"] == 2
               and re.fullmatch(r"(?:global|bot):[^\s]+", table["writer_identity"])
               and table["conflictSuffixes"] == list(fs.CONFLICT_SUFFIXES)
               and isinstance(table["hosts"], dict), "INVALID_STATUS")
    # A published WAL can have one damaged archive. Defer that entry's
    # validation to replay so other bots can still finish their own prune.
    published = pending and compute_plan_sha256(pending.get("new_status")) == compute_plan_sha256(table)
    names = set()
    for slug, record in table["bots"].items():
        slug_ok(slug)
        fs.validate_bundle(record["bundle"])
        fs.require(record["snapshots"], "NO_SNAPSHOT")
        for snap in record["snapshots"]:
            path = snapshot_path(root, snap)
            fs.require(path.name not in names, "DUPLICATE_SNAPSHOT")
            names.add(path.name)
            if not published or slug not in pending["per_bot_commits"]:
                fs.ensure_single_hardlink(path)
    slugs = set(table["bots"])
    if pending:
        for slug, entry in pending["per_bot_commits"].items():
            slug_ok(slug)
            slugs.add(slug)
            for snap in entry["record"]["snapshots"] + entry["delete"]:
                names.add(snapshot_path(root, snap).name)
    for folder, known in (("snapshots", names), ("latest", slugs)):
        if (root / folder).exists():
            for item in (root / folder).iterdir():
                fs.require(item.name in known, "UNTRACKED_ASSET")
                fs.validate_no_link_ancestors(item)
    return ("owned" if table["writer_identity"] == writer else "foreign"), table


def cleanup_mirror(folder, manifest, *, remove_all=False):
    extras, directories = fs.check_mirror_conflicts(folder, manifest, remove_all=remove_all)
    if remove_all:
        directories.append(folder)
    try:
        for path in extras + directories:
            if fs.conflict_path(path.relative_to(folder)):
                raise fs.MirrorConflict()
            fs.validate_no_link_ancestors(path)
            if path.is_dir():
                path.rmdir()
            else:
                fs.ensure_single_hardlink(path)
                path.unlink()
    except OSError:
        # A sync client can populate a previously empty directory during cleanup.
        fs.check_mirror_conflicts(folder, manifest)
        raise
    # A late arrival is never added to the deletion plan.
    fs.check_mirror_conflicts(folder, manifest)


def diff_sync_latest_dir(folder, bundle, files, stage):
    fs.ensure_private_dir(folder)
    cleanup_mirror(folder, bundle["files"])
    for name, meta in bundle["files"].items():
        dest = fs.validate_no_link_ancestors(folder / name)
        current = fs.fingerprint(dest)
        if current != fs.expected(meta):
            if current is not None and fs.conflict_path(Path(name)):
                raise fs.MirrorConflict()
            dest.parent.mkdir(parents=True, exist_ok=True)
            fs.verify_data(files[name], meta)
            if fs.conflict_path(Path(name)):
                # A sync client may win the race after the fingerprint check.
                try:
                    with dest.open("xb") as stream:
                        if os.name != "nt":
                            os.fchmod(stream.fileno(), meta["mode"])
                        stream.write(files[name])
                        stream.flush()
                        os.fsync(stream.fileno())
                except FileExistsError as error:
                    raise fs.MirrorConflict() from error
            else:
                fs.atomic_write_bytes(dest, files[name], mode=meta["mode"], staging_dir=stage, retries=3)
    fs.atomic_write_json(folder / "bundle.json", bundle, staging_dir=stage, retries=3)
    fs.verify_latest_mirror(folder, bundle)


def sync_tools(root, stage):
    data = Path(fs.__file__).read_bytes()
    entries = {"tools/restore_bot.py": data, "README.md": README,
               "tools/restore_bot.py.sha256": (fs.sha256_bytes(data) + "  restore_bot.py\n").encode()}
    for name, content in entries.items():
        path = root / name
        if not path.exists() or fs.sha256_file(path) != fs.sha256_bytes(content):
            fs.atomic_write_bytes(path, content, staging_dir=stage)
        fs.require(fs.sha256_file(path) == fs.sha256_bytes(content), "TOOL_MISMATCH")


def stage_root(root, table, protected=()):
    if not root.exists():
        fs.ensure_private_dir(root)
    fs.check_root(root)
    stage = fs.ensure_private_dir(root / fs.STAGING_REL)
    for item in stage.iterdir():
        if item.name not in protected:
            fs.ensure_single_hardlink(item)
            item.unlink()
    if not (root / "status.json").exists():
        fs.atomic_write_json(root / "status.json", table, staging_dir=stage)
        fs.require(config.optional(root / "status.json") == table, "STATUS_READBACK_FAILED")
    for name in ("latest", "snapshots"):
        fs.ensure_private_dir(root / name)
    return stage


def make_archive(stage, bundle, files):
    name = uuid.uuid4().hex + ".tar.gz"
    temp = stage / name
    with temp.open("xb") as output:
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            def add(key, data, mode):
                member = tarfile.TarInfo(key)
                member.size = len(data)
                member.mode = mode
                archive.addfile(member, io.BytesIO(data))
            add("bundle.json", json.dumps(bundle, sort_keys=True).encode(), 0o600)
            for key, meta in bundle["files"].items():
                add(key, files[key], meta["mode"])
        output.flush()
        os.fsync(output.fileno())
    fs.require(fs.read_archive(temp, retain=False)[0] == bundle, "ARCHIVE_CHECK_FAILED")
    return dict(name=name, sha256=fs.sha256_file(temp), created_at=time.time())


def prepare(root, stage, old, batch, policy, alerts):
    commits = {}
    for slug, (bundle, files) in batch.items():
        previous = old["bots"].get(slug)
        try:
            fs.check_mirror_conflicts(root / "latest" / slug, previous["bundle"]["files"] if previous else {})
            history = previous["snapshots"][:] if previous else []
            for snap in history:
                verified(root, snap)
            fresh = not previous or previous["bundle"] != bundle
            if fresh:
                history.insert(0, make_archive(stage, bundle, files))
            cutoff = time.time() - policy["days"] * 86400
            keep = [s for i, s in enumerate(history)
                    if i < policy["keepLast"] or s["created_at"] >= cutoff][:policy["maxSnapshots"]]
            commits[slug] = dict(record=dict(bundle=bundle, snapshots=keep), previous=previous,
                                 temporary=history[0]["name"] if fresh else None, mirror_synced=False,
                                 delete=[s for s in history if s not in keep])
        except fs.MirrorConflict as error:
            alerts.append(dict(code=str(error), slug=slug))
        except (OSError, ValueError, tarfile.TarError, EOFError):
            alerts.append(dict(code="BOT_COMMIT_FAILED", slug=slug))
    return commits


def publish_bot(root, stage, slug, entry, files):
    folder = root / "latest" / slug
    previous = entry["previous"]
    fs.check_mirror_conflicts(folder, previous["bundle"]["files"] if previous else {})
    record = entry["record"]
    snap = record["snapshots"][0]
    path = snapshot_path(root, snap)
    if entry["temporary"]:
        fs.require(entry["temporary"] == path.name, "INVALID_WAL")
        temp = fs.validate_no_link_ancestors(stage / path.name)
        if not path.exists():
            fs.ensure_single_hardlink(temp)
            fs.require(fs.sha256_file(temp) == snap["sha256"], "BAD_STAGING")
            os.replace(temp, path)
    if files is None:
        verified(root, snap)
    bundle = record["bundle"]
    try:
        fs.verify_latest_mirror(folder, bundle)
        return
    except fs.MirrorConflict:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if files is None or not entry["temporary"]:
        actual, files = fs.read_archive(path)
        fs.require(actual == bundle, "ARCHIVE_BUNDLE_CHANGED")
    diff_sync_latest_dir(folder, bundle, files, stage)


def revert_bot(root, stage, slug, entry):
    previous = entry["previous"]
    folder = root / "latest" / slug
    fs.check_mirror_conflicts(folder, previous["bundle"]["files"] if previous else {})
    if previous and entry.get("conflict"):
        # Leave a manually resolved mirror for the next normal sync. Rebuilding
        # from the old archive could recreate a conflict the user just removed.
        fs.check_mirror_conflicts(folder, entry["record"]["bundle"]["files"])
    elif previous:
        archive = verified(root, previous["snapshots"][0])
        bundle, files = fs.read_archive(archive)
        fs.require(bundle == previous["bundle"], "ARCHIVE_BUNDLE_CHANGED")
        diff_sync_latest_dir(folder, bundle, files, stage)
    elif folder.exists():
        cleanup_mirror(folder, {}, remove_all=True)
    if entry["temporary"]:
        snap = entry["record"]["snapshots"][0]
        if snapshot_path(root, snap).exists():
            verified(root, snap).unlink()


def replay(root, wal, writer, alerts, batch=None):
    journal = config.optional(wal)
    fs.require(journal["writer_identity"] == writer and journal["root"] == str(root), "WAL_MISMATCH")
    commits = journal["per_bot_commits"]
    _, current = inspect(root, writer, journal)
    status = root / "status.json"
    old_hash = journal["original_sha"]
    new = journal.get("new_status")
    published = new is not None and compute_plan_sha256(current) == compute_plan_sha256(new)
    conflicts = set()
    if not published:
        fs.require(fs.sha256_file(status) == old_hash, "WAL_TABLE_CHANGED")
        stage = stage_root(root, current, {entry["temporary"] for entry in commits.values()})
        new = dict(current, writer_identity=writer, bots=current["bots"].copy(), hosts=journal["hosts"])
        for slug, entry in commits.items():
            slug_ok(slug)
            fs.require(entry["previous"] == current["bots"].get(slug), "WAL_BOT_CHANGED")
            fs.validate_bundle(entry["record"]["bundle"])
            if entry.get("failed"):
                new["hosts"].pop(entry["record"]["bundle"]["host_id"], None)
                continue
            try:
                files = batch[slug][1] if batch else None
                publish_bot(root, stage, slug, entry, files)
            except (OSError, ValueError, tarfile.TarError, EOFError) as error:
                if isinstance(error, fs.MirrorConflict):
                    entry["conflict"] = True
                    conflicts.add(slug)
                    alerts.append(dict(code=str(error), slug=slug))
                else:
                    alerts.append(dict(code="BOT_COMMIT_FAILED", slug=slug))
                entry.update(failed=True, mirror_synced=False)
                new["hosts"].pop(entry["record"]["bundle"]["host_id"], None)
                fs.atomic_write_json(wal, journal)
            else:
                entry["mirror_synced"] = True
                new["bots"][slug] = entry["record"]
                fs.atomic_write_json(wal, journal)
        sync_tools(root, stage)
        fs.check_root(root)
        journal["new_status"] = new
        fs.atomic_write_json(wal, journal)
        fs.require(fs.sha256_file(status) == old_hash, "WAL_TABLE_CHANGED")
        fs.atomic_write_json(status, new, staging_dir=stage)
    fs.require(compute_plan_sha256(config.optional(status)) == compute_plan_sha256(new),
               "STATUS_READBACK_FAILED")
    # Repair failed mirrors after publishing healthy peers. Keep the WAL if
    # even the old mirror cannot be reconstructed, so restart can retry it.
    repairs_pending = False
    for slug, entry in commits.items():
        if entry.get("failed"):
            fs.require(new["bots"].get(slug) == entry["previous"], "WAL_MISMATCH")
            if slug in conflicts:
                repairs_pending = True
                continue
            try:
                revert_bot(root, fs.ensure_private_dir(root / fs.STAGING_REL), slug, entry)
            except fs.MirrorConflict as error:
                alerts.append(dict(code=str(error), slug=slug))
                if not entry.get("conflict"):
                    entry["conflict"] = True
                    fs.atomic_write_json(wal, journal)
                repairs_pending = True
            except (OSError, ValueError, tarfile.TarError, EOFError):
                alerts.append(dict(code="MIRROR_REPAIR_PENDING", slug=slug))
                repairs_pending = True
        elif entry["mirror_synced"]:
            try:
                record = new["bots"][slug]
                fs.require(compute_plan_sha256(record) == compute_plan_sha256(entry["record"]),
                           "WAL_MISMATCH")
                fs.check_mirror_conflicts(root / "latest" / slug, record["bundle"]["files"])
                if published or batch is None:
                    for retained in record["snapshots"]:
                        verified(root, retained)
            except fs.MirrorConflict as error:
                alerts.append(dict(code=str(error), slug=slug))
                if not entry.get("conflict"):
                    entry["conflict"] = True
                    fs.atomic_write_json(wal, journal)
                repairs_pending = True
                continue
            except (KeyError, OSError, ValueError):
                alerts.append(dict(code="RETAINED_ARCHIVE_UNVERIFIED", slug=slug))
                repairs_pending = True
                continue
            for snap in entry["delete"]:
                fs.require(snap in entry["previous"]["snapshots"]
                           and snap not in entry["record"]["snapshots"], "UNSAFE_PRUNE")
                if snapshot_path(root, snap).exists():
                    verified(root, snap).unlink()
        else:
            raise ValueError("WAL_MISMATCH")
    if not repairs_pending:
        wal.unlink()
    return new


def commit(root, wal, writer, old, batch, hosts, policy, alerts):
    stage = stage_root(root, old)
    commits = prepare(root, stage, old, batch, policy, alerts)
    for slug in batch.keys() - commits.keys():
        hosts.pop(batch[slug][0]["host_id"], None)
    journal = dict(root=str(root), original_sha=fs.sha256_file(root / "status.json"),
                   writer_identity=writer, per_bot_commits=commits, hosts=hosts)
    fs.require(not wal.exists(), "PENDING_COMMIT")
    fs.atomic_write_json(wal, journal)
    return replay(root, wal, writer, alerts, batch)
