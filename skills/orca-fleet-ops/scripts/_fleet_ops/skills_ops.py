"""Global skill inventory, immutable sources, migrations and native extensions."""
import ctypes
import io
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
import zipfile

from _shared import _fleet_fs as fs, _fleet_common as common, _orca_remote as remote
from _fleet_ops import state_tx as tx

ROOTS = {"agents": ".agents", "claude": ".claude", "codex": ".codex", "gemini": ".gemini"}
LIMIT = 64 * 1024 * 1024


def root(tool="agents"):
    return fs.canonical_no_link_path(Path.home() / ROOTS[tool] / "skills")


def name_key(value):
    return unicodedata.normalize("NFC", value).casefold()


def unique(names):
    if len(set(map(name_key, names))) != len(names):
        raise ValueError("Case or normalization collision")


def fail(error):
    raise error


def tree_hash(path):
    fs.validate_no_link_ancestors(path)
    entries = {}
    for folder, dirs, files in os.walk(path, onerror=fail):
        unique(dirs + files)
        dirs[:] = [d for d in dirs if d not in (".venv", ".git", "__pycache__")]
        for name in dirs + files:
            child = Path(folder) / name
            rel = child.relative_to(path).as_posix()
            if "\\" in rel or fs.is_link_or_reparse(child):
                raise ValueError("Unsafe tree member")
            fs.validate_portable_relpath(rel)
            if name in files:
                fs.ensure_single_hardlink(child)
                entries[rel] = fs.sha256_file(child)
    return tx.digest(entries)


def link_matches(path, target):
    if not fs.is_link_or_reparse(path):
        return False
    if os.name == "nt" and path.lstat().st_reparse_tag != stat.IO_REPARSE_TAG_MOUNT_POINT:
        return False
    # Compare the link text before consulting any target filesystem.
    raw = os.readlink(path)
    if os.name == "nt":
        raw = raw.removeprefix("\\\\?\\").removeprefix("\\??\\")
    return fs.lexical_path_key(os.path.abspath(path.parent / raw)) == fs.lexical_path_key(target)


def inventory():
    rows = []
    for tool in ROOTS:
        folder = root(tool)
        if not folder.exists():
            continue
        children = sorted(p for p in folder.iterdir() if not p.name.startswith("."))
        unique([p.name for p in children])
        for child in children:
            row = dict(tool=tool, name=child.name)
            if fs.is_link_or_reparse(child):
                row.update(link=True, valid=tool != "agents" and link_matches(child, root() / child.name)
                           and not fs.is_link_or_reparse(root() / child.name)
                           and (root() / child.name).is_dir())
            elif child.is_dir():
                row.update(link=False, tree_sha256=tree_hash(child),
                           local_venv=os.path.lexists(child / ".venv"),
                           valid=(child / "SKILL.md").is_file())
            else:
                continue
            rows.append(row)
    return rows


def ntfs(path):
    if os.name != "nt":
        return
    while not path.exists():
        if path == path.parent:
            raise ValueError("Missing volume")
        path = path.parent
    volume = ctypes.create_unicode_buffer(32768)
    kind = ctypes.create_unicode_buffer(256)
    api = ctypes.windll.kernel32
    if (not api.GetVolumePathNameW(str(path), volume, len(volume))
            or not api.GetVolumeInformationW(volume.value, None, 0, None, None, None, kind, len(kind))
            or kind.value != "NTFS"):
        raise ValueError("NTFS junction required")


def add_link(plan, tool, name, replace=False):
    if tool == "agents":
        raise ValueError("Cannot link the canonical root")
    path, target = root(tool) / name, root() / name
    if link_matches(path, target):
        return
    if os.path.lexists(path) and not fs.is_link_or_reparse(path) and not replace:
        raise ValueError("Migrate existing directory first")
    ntfs(path.parent)
    ntfs(target.parent)
    if os.name == "nt" and re.search(r'[%!&|<>^"\r\n]', str(path) + str(target)):
        raise ValueError("Unsafe junction name")

    def create():
        path.parent.mkdir(parents=True, exist_ok=True)
        fs.canonical_no_link_path(target)
        if not target.is_dir():
            raise ValueError("Missing canonical skill")
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(path), str(target)],
                           check=True, capture_output=True, timeout=15)
        else:
            path.symlink_to(target, target_is_directory=True)
        if not link_matches(path, target):
            raise tx.RecoveryRequired("Invalid skill link")

    plan.change(path, dict(kind="link", target=str(target)), create)


def migrate(plan, base, config, stage, answers):
    plan.tree_hash = tree_hash
    rows = inventory()
    plan.details.update(stage=stage, inventory=rows)
    if base["skills"] != config["skills"] or config["migration"] != base["migration"]:
        raise ValueError("Migration is shadowed by overrides")
    current = base["migration"]
    registered = {item["name"]: item for item in base["skills"]}
    if stage == 1:
        if current and current["stage"] == 1:
            raise ValueError("Resume the existing migration at stage 2")
        choices = answers.get("choices", {})
        grouped = {}
        for row in rows:
            if not row["link"]:
                grouped.setdefault(row["name"], {})[row["tool"]] = row
        unique(list(grouped))
        selected = {}
        for name, variants in grouped.items():
            if name in registered:
                continue
            choice = choices.get(name)
            if choice == "ignored":
                registered[name] = dict(name=name, source="ignored")
                continue
            if not choice and len({r["tree_sha256"] for r in variants.values()}) > 1:
                raise ValueError("Choose the authoritative tool for " + name)
            source = choice or ("agents" if "agents" in variants else next(iter(variants)))
            row = variants[source]
            moving_venv = any(r["local_venv"] for r in variants.values()
                              if r["tool"] != "agents" or source != "agents")
            if not row["valid"] or moving_venv:
                raise ValueError("Resolve invalid skill or local .venv before moving " + name)
            target, origin = root() / name, root(source) / name
            if fs.is_link_or_reparse(target):
                raise ValueError("Canonical skill cannot be a link")
            if source != "agents":
                def copy(src=origin, dst=target, expected=row["tree_sha256"]):
                    if tree_hash(src) != expected:
                        raise ValueError("Migration source drift")
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    original = tx.image(src)
                    shutil.copytree(src, dst, symlinks=True)
                    if tree_hash(dst) != expected:
                        raise tx.RecoveryRequired("Migration copy mismatch")
                    return original
                plan.change(target, dict(expected_tree_sha256=row["tree_sha256"]), copy)
            selected[name] = [tool for tool in variants if tool != "agents"]
            for tool in selected[name]:
                add_link(plan, tool, name, replace=True)
        current = dict(id=tx.digest(rows), stage=1, selected=selected)
    else:
        if not current or current["stage"] != 1:
            raise ValueError("Stage 1 required")
        for name, links in current["selected"].items():
            if not any(r["name"] == name and r["tool"] == "agents" and r["valid"] for r in rows):
                raise ValueError("Missing migration target")
            if any(not link_matches(root(tool) / name, root() / name) for tool in links):
                raise ValueError("Migration link changed: " + name)
            source = answers.get("registrations", {}).get(name, {"source": "local_only"})
            registered[name] = dict(source, name=name, links=links)
        current = dict(current, stage=2)
    plan.details["migration"] = current
    plan.config(dict(base, migration=current, skills=list(registered.values())))


def archive_files(data, prefix):
    files, seen, members, total = {}, {}, set(), 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if len(archive.infolist()) > 5000:
            raise ValueError("Too many archive entries")
        for info in archive.infolist():
            name = info.orig_filename.removesuffix("/")
            mode = info.external_attr >> 16
            total += info.file_size
            if ("\\" in name or total > LIMIT or info.file_size > max(1, info.compress_size) * 250
                    or stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)):
                raise ValueError("Unsafe archive member")
            if name in members:
                raise ValueError("Duplicate archive entry")
            members.add(name)
            parts = fs.validate_portable_relpath(name).parts
            for i in range(1, len(parts)+1):
                part = "/".join(parts[:i])
                if seen.setdefault(name_key(part), part) != part:
                    raise ValueError("Archive path collision")
            if info.is_dir() or not name.startswith(prefix):
                continue
            rel = name[len(prefix):]
            if rel in files or set(parts) & {".git", ".venv", "__pycache__"}:
                raise ValueError("Duplicate or reserved archive entry")
            files[rel] = archive.read(info)
    if "SKILL.md" not in files:
        raise ValueError("Missing SKILL.md")
    return files


def github_source(row):
    repo = row["repo"]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError("Invalid repository")

    def api(path):
        res = common.http_fetch_url(f"https://api.github.com/repos/{repo}/{path}",
                                    allowed_hosts={"api.github.com"})
        if res["status"] != 200:
            raise ValueError("GitHub metadata unavailable")
        return fs.loads_strict_json(res["data"].decode())

    tag = row.get("tag") or api("releases/latest")["tag_name"]
    if not re.fullmatch(r"[\w.-]+", tag):
        raise ValueError("Invalid release tag")
    obj = api("git/ref/tags/" + tag)["object"]
    for _ in range(6):
        sha = obj["sha"]
        if not re.fullmatch("[a-f0-9]{40}", sha):
            raise ValueError("Invalid Git object")
        if obj["type"] == "commit":
            break
        if obj["type"] != "tag":
            raise ValueError("Unexpected tag target")
        obj = api("git/tags/" + sha)["object"]
    else:
        raise ValueError("Tag chain too deep")
    response = common.http_fetch_url(f"https://codeload.github.com/{repo}/zip/{sha}",
                                     allowed_hosts={"codeload.github.com"}, max_bytes=LIMIT)
    if response["status"] != 200:
        raise ValueError("Archive unavailable")
    return response["data"], repo.split("/")[1] + "-" + sha + "/"


def run_local(argv, cwd, variables):
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise ValueError("Expected an argument array")
    args = [arg.format_map(variables) for arg in argv] if variables else argv
    executable = shutil.which(args[0])
    if not executable:
        raise ValueError("Executable unavailable")
    subprocess.run([executable, *args[1:]], cwd=cwd, shell=False, check=True, timeout=120,
                   stdin=subprocess.DEVNULL, capture_output=True, env=remote.sanitized_orca_env())


def replacement(plan, row, config):
    name = row["name"]
    path = root() / name
    fs.validate_no_link_ancestors(path)
    venv = config.get("localVenv", {}).get(name)
    if os.path.lexists(path / ".venv") and not venv:
        raise ValueError("localVenv rebuild and verify required")
    if venv and not all(isinstance(venv.get(k), list) and venv[k] for k in ("rebuild", "verify")):
        raise ValueError("Missing localVenv contract")
    if row["source"] == "github_release":
        data, prefix = github_source(row)
    else:
        archive = tx.public_path(row["archive"])
        if fs.ensure_single_hardlink(archive).st_size > LIMIT:
            raise ValueError("Oversized archive")
        data, prefix = archive.read_bytes(), ""
        if fs.sha256_bytes(data) != row["sha256"]:
            raise ValueError("Archive digest mismatch")
    if row.get("subdir"):
        prefix += fs.validate_portable_relpath(row["subdir"]).as_posix() + "/"
    files = archive_files(data, prefix)
    expected = tx.digest({key: fs.sha256_bytes(value) for key, value in files.items()})
    if row.get("expected_tree_sha256", expected) != expected:
        raise ValueError("Unexpected archive tree")
    plan.details["expected_trees"][name] = expected
    if path.exists() and tree_hash(path) == expected:
        return

    def install():
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent, prefix=".ofo-stage-") as temp:
            staged = Path(temp) / name
            for key, content in files.items():
                dest = staged / key
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
            if tree_hash(staged) != expected or os.path.lexists(path):
                raise ValueError("Staging verification failed")
            approved = tx.image(staged)
            staged.rename(path)
            return approved

    def rebuild():
        # Environment launchers embed absolute paths, so build under the final name.
        env = path / ".venv"
        variables = dict(python=sys.executable, venv=str(env),
                         venv_python=str(env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")))
        run_local(venv["rebuild"], path, variables)
        run_local(venv["verify"], path, variables)
        if not Path(variables["venv_python"]).is_file():
            raise ValueError("Missing rebuilt environment")

    plan.change(path, dict(expected_tree_sha256=expected, archive_sha256=fs.sha256_bytes(data)), install)
    if venv:
        plan.rebuilds[path] = (rebuild, lambda: tree_hash(path) == expected)


def installed():
    return remote.run_orca_cli_minimal(["skills", "installed", "--environment", "local", "--json"])["skills"]


def installed_sources():
    sources = {}
    for row in installed():
        name, kind = row["name"], row["sourceKind"]
        if not name or not kind or not row["id"] or not isinstance(row["providers"], list):
            raise ValueError("Invalid installed skill")
        group = sources.setdefault(name, {}).setdefault(kind, [])
        group.append(dict(id=row["id"], providers=sorted(row["providers"]), sourceLabel=row["sourceLabel"]))
    for kinds in sources.values():
        for group in kinds.values():
            group.sort(key=tx.digest)
    return sources


def native_update(names, *, dry_run=True):
    if not names and not dry_run:
        raise ValueError("Explicit skill selection required")
    options = [arg for name in names for arg in ("--skill", name)] or ["--all"]
    if dry_run:
        options.append("--dry-run")
    env = remote.sanitized_orca_env()
    proc = subprocess.run([remote.resolve_orca_bin(env), "skills", "update", *options, "--json"],
                          stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=30)
    if proc.returncode:
        raise RuntimeError("Native skills update failed")
    result = fs.loads_strict_json(proc.stdout.decode())
    executed = not dry_run
    if (not isinstance(result, dict) or result.get("executed") is not executed
            or result.get("scope") != "global" or result.get("notInstalled")):
        raise ValueError("Unexpected native update scope or missing installation")
    digest = result["planDigest"]
    tx.check_hash(digest)
    plan = result["plan"]
    if plan.get("planDigest", digest) != digest or not isinstance(plan["skills"], list):
        raise ValueError("Invalid native update plan")
    updates = {}
    for item in plan["skills"]:
        name = item["name"]
        tx.check_hash(item["digest"])
        if (not name or name in updates or not isinstance(item["ops"], list) or not item["ops"]
                or any(not op.get("kind") or not op.get("path") for op in item["ops"])):
            raise ValueError("Invalid native skill operations")
        updates[name] = item
    if names and set(names) != updates.keys():
        raise ValueError("Unexpected native targets")
    return digest, updates


def shared_targets(updates):
    targets = {}
    for name, item in updates.items():
        shared = [op for op in item["ops"] if op["role"] == "shared"]
        if (len(shared) != 1 or Path(shared[0]["path"]) != root() / name
                or any(op.get("cleanup") or (op["role"] != "shared" and op["kind"] != "keep")
                       for op in item["ops"])):
            raise ValueError("Native update outside shared target")
        op = shared[0]
        if op["kind"] not in ("keep", "update", "write", "replace", "install"):
            raise ValueError("Unsupported native operation")
        targets[name] = op["kind"]
    return targets


def plan_bundled(plan, names, registered):
    digest, updates = native_update(names)
    targets = shared_targets(updates)
    digests = {name: item["digest"] for name, item in updates.items()}
    plan.details.update(native_plan=digest, bundled_digests=digests)
    for name, kind in targets.items():
        path = root() / name
        fs.validate_no_link_ancestors(path)
        if not path.is_dir() or set(child.name for child in path.iterdir()) != {"SKILL.md"}:
            raise ValueError("Expected a plain shared bundled skill")
        # Orca hashes SKILL.md. The transaction uses the portable path-to-hash manifest.
        expected = tx.digest({"SKILL.md": digests[name]})
        if registered[name].get("expected_tree_sha256", expected) != expected:
            raise ValueError("Bundled tree differs from registration")
        plan.details["expected_trees"][name] = expected
        if kind == "keep":
            if tree_hash(path) != expected:
                raise ValueError("Native keep does not match installed tree")
        else:
            plan.in_place(path, expected)

    def execute():
        if native_update(names) != (digest, updates):
            raise ValueError("Native plan drift")
        if native_update(names, dry_run=False) != (digest, updates):
            raise tx.RecoveryRequired("Unexpected executed native plan")
        _, after = native_update(names)
        if (any(kind != "keep" for kind in shared_targets(after).values())
                or any(after[name]["digest"] != digests[name] for name in names)):
            raise tx.RecoveryRequired("Native update not confirmed")

    if any(kind != "keep" for kind in targets.values()):
        plan.batch.append(execute)


def plugins():
    return remote.run_orca_cli_minimal(["plugin", "list", "--environment", "local", "--json"])["plugins"]


def update_plugins(keys, prior):
    items = []
    for key in keys:
        try:
            proc = subprocess.run([remote.resolve_orca_bin(), "plugin", "update", key,
                                   "--environment", "local", "--json"], capture_output=True,
                                  timeout=90, env=remote.sanitized_orca_env(), stdin=subprocess.DEVNULL)
            ok = proc.returncode == 0 and fs.loads_strict_json(proc.stdout.decode()).get("ok") is True
        except (subprocess.SubprocessError, OSError, ValueError, AttributeError):
            items.append(dict(key=key, status="unknown"))
            return 3, dict(status="recovery_required", changed_any=prior or len(items) > 1, plugins=items)
        if proc.returncode == 3:
            items.append(dict(key=key, status="permission_required", changed=False))
            return 2, dict(status="blocked", changed_any=prior or len(items) > 1, plugins=items)
        if not ok:
            items.append(dict(key=key, status="unknown"))
            return 3, dict(status="recovery_required", changed_any=prior or len(items) > 1, plugins=items)
        items.append(dict(key=key, status="updated", changed=True))
    return 0, dict(status="verified_committed", changed_any=True, plugins=items)


def apply_skills(plan, config):
    registered = {item["name"]: item for item in config["skills"] if item["source"] != "ignored"}
    external = [name for name, item in registered.items() if item["source"] == "external_command"]
    bundled = [name for name, item in registered.items() if item["source"] == "orca_bundled"]
    plan.tree_hash = tree_hash
    plan.details["expected_trees"] = {}
    if external:
        cmd = config.get("external_command", {})
        affected = cmd.get("affected_skills")
        argv = cmd.get("argv")
        if (cmd.get("enabled") is not True or not affected or sorted(affected) != sorted(external)
                or not isinstance(argv, list) or not argv or not shutil.which(argv[0])):
            raise ValueError("Explicit external_command approval and complete affected_skills required")
        argv = [shutil.which(argv[0]), *argv[1:]]
        plan.details.update(affected_skills=affected, executable=argv[0], argv_sha256=tx.digest(argv))
        for name in external:
            expected = registered[name]["expected_tree_sha256"]
            if not re.fullmatch("[a-f0-9]{64}", expected):
                raise ValueError("Pin every external tree")
            plan.details["expected_trees"][name] = expected
            plan.in_place(root() / name, expected)
        plan.batch.append(lambda: run_local(argv, root(), {}))
    if bundled:
        plan_bundled(plan, bundled, registered)
    for name, item in registered.items():
        path = root() / name
        fs.validate_no_link_ancestors(path)
        if item["source"] in ("zip", "github_release"):
            replacement(plan, item, config)
        elif item["source"] == "local_only":
            fs.ensure_single_hardlink(path / "SKILL.md")
            plan.details["expected_trees"][name] = tree_hash(path)
        for tool in item.get("links", []):
            add_link(plan, tool, name)

    def verify():
        for name, expected in plan.details["expected_trees"].items():
            if tree_hash(root() / name) != expected:
                raise ValueError("Unexpected installed tree: " + name)
        sources = installed_sources()
        for name, item in registered.items():
            if "home" not in sources.get(name, {}):
                raise ValueError("Unverified home installation: " + name)
            for tool in item.get("links", []):
                if not link_matches(root(tool) / name, root() / name):
                    raise ValueError("Missing link")
                if config["aiCliStates"].get(tool, "active") == "active" and shutil.which(tool):
                    run_local([tool, "--version"], root(), {})

    if plan.batch:
        mutable = {Path(row["path"]).name for row in plan.changes if row["expected"].get("in_place")}

        def protected():
            snapshots = {}
            for child in root().iterdir():
                if child.name not in mutable:
                    snapshots[child.name] = tx.image(child)
                    continue
                fs.validate_no_link_ancestors(child)
                for folder, dirs, _ in os.walk(child, onerror=fail):
                    for name in set(dirs) & {".git", ".venv", "__pycache__"}:
                        path = Path(folder) / name
                        snapshots[path.relative_to(root()).as_posix()] = tx.image(path)
                        dirs.remove(name)
            return snapshots

        plan.protected = protected
    if not plan.changes:
        verify()
    else:
        plan.verify = verify
    keys = [row["name"] for row in config["plugins"] if row.get("update") is True]
    if config["plugins"]:
        current = plugins()
        if {r["name"] for r in config["plugins"]} - {item["pluginKey"] for item in current}:
            raise ValueError("Uninstalled plugin")
    if keys:
        plan.details.update(plugin_keys=keys, plugin_recovery="Native plugins cannot be rolled back",
                            installed_plugins_sha256=tx.digest(current))
        plan.after = lambda: update_plugins(keys, bool(plan.changes))
