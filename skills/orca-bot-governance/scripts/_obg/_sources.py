"""Resolve a source once per run. Only requested package blobs enter a plan."""
import base64
import gzip
import io
import os
from pathlib import Path
import re
import subprocess
import tarfile
from urllib.error import HTTPError
from urllib.parse import quote
import zlib

import _target_ops as fs
from _shared import _fleet_common as common

MB = 1024 * 1024
SHA = re.compile("[0-9a-f]{40}")


def git_tree(source):
    root = fs.canonical_no_link_path(source["path"])
    def git(*args, data=None):
        return subprocess.run(["git", "--no-replace-objects", "-C", root, *args],
                              input=data, capture_output=True, check=True, timeout=60).stdout
    fs.require(not git("for-each-ref", "refs/replace"), "Git replacement objects")
    ref = source.get("ref", "HEAD")
    commit = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    fs.require(SHA.fullmatch(commit), "Expected exact Git commit")
    rows = []
    for item in git("ls-tree", "-r", "-z", commit).split(b"\0"):
        if not item:
            continue
        meta, path = item.split(b"\t", 1)
        mode, kind, oid = meta.split()
        fs.require(kind == b"blob" and mode in (b"100644", b"100755"), "Unsupported Git object")
        rows.append((path.decode(), oid, mode))
    fs.unique_paths([row[0] for row in rows])
    stream = io.BytesIO(git("cat-file", "--batch", data=b"".join(oid + b"\n" for _, oid, _ in rows)))
    files, executable = {}, []
    for name, oid, mode in rows:
        actual, kind, size = stream.readline().split()
        fs.require(actual == oid and kind == b"blob", "Git object mismatch")
        files[name] = stream.read(int(size))
        fs.require(len(files[name]) == int(size) and stream.read(1) == b"\n", "Truncated Git object")
        if mode == b"100755":
            executable.append(name)
    return files, executable, commit


class LimitedArchive(gzip.GzipFile):
    """Count the complete gzip stream, including tar padding and discarded members."""
    def __init__(self, raw):
        super().__init__(fileobj=io.BytesIO(raw), mode="rb")
        self.remaining = 16 * MB

    def read(self, size=-1):
        limit = self.remaining + 1
        chunk = super().read(limit if size < 0 else min(size, limit))
        self.remaining -= len(chunk)
        fs.require(self.remaining >= 0, "Expanded archive too large")
        return chunk


def unpack_archive(raw):
    fs.require(len(raw) <= 5 * MB, "Compressed archive too large")
    names, files, executable = set(), {}, []
    root = None
    with LimitedArchive(raw) as stream, tarfile.open(fileobj=stream, mode="r|") as archive:
        for count, item in enumerate(archive, 1):
            fs.require(count <= 500 and 0 <= item.size <= 2 * MB and (item.isdir() or item.isfile())
                       and not item.issparse(), "Unsafe archive member")
            fs.portable(item.name)
            fs.require(item.name not in names, "Duplicate archive member")
            names.add(item.name)
            prefix, _, name = item.name.partition("/")
            root = root or prefix
            fs.require(prefix == root, "Multiple archive roots")
            if item.isdir():
                continue
            fs.portable(name)
            files[name] = archive.extractfile(item).read(2 * MB + 1)
            fs.require(len(files[name]) == item.size, "Truncated archive")
            if item.mode & 0o111:
                executable.append(name)
        while stream.read(64 * 1024):
            pass
    fs.unique_paths(names)
    return files, executable


def fetch(url, etag=None):
    try:
        response = common.http_fetch_url(url, allowed_hosts={"api.github.com", "codeload.github.com"},
                                         token=os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN"), etag=etag)
    except HTTPError as exc:
        response = dict(status=exc.code, retry_after=(exc.headers or {}).get("Retry-After"))
    if response["status"] in (403, 429):
        raise ValueError("UNKNOWN rate limit, retry after " + str(response.get("retry_after") or "unknown"))
    fs.require(response["status"] in (200, 304), "UNKNOWN GitHub response")
    return response


class Sources:
    def __init__(self, state):
        self.cache = state / "cache"
        self.loaded = {}

    def github(self, repo, ref, metadata_only=False):
        key = fs.digest([repo, ref])
        refs = fs.ensure_private_dir(self.cache) / "refs.json"
        records = fs.read_json(refs) if refs.exists() else {}
        if SHA.fullmatch(ref):
            commit = ref
        else:
            record = records.get(key, {})
            url = f"https://api.github.com/repos/{repo}/commits/{quote(ref, safe='')}"
            result = fetch(url, record.get("etag"))
            if result["status"] == 304:
                commit = record.get("commit", "")
                fs.require(SHA.fullmatch(commit), "UNKNOWN cached commit")
            else:
                commit = fs.loads_strict_json(result["data"].decode())["sha"]
                fs.require(SHA.fullmatch(commit), "Invalid commit")
                records[key] = dict(commit=commit, etag=result.get("etag"))
                fs.atomic_write_json(refs, records)
        cache_id = fs.digest([repo, commit])
        path = fs.ensure_private_dir(self.cache / "archives") / (cache_id + ".tar.gz")
        manifest = fs.ensure_private_dir(self.cache / "manifests") / (cache_id + ".json")
        meta = None
        if fs.validate_no_link_ancestors(manifest).exists():
            meta = fs.read_json(manifest)
            checksum = meta.pop("integrity")
            fs.require(checksum == fs.digest(meta) and meta["commit"] == commit and meta["repo"] == repo,
                       "Cache manifest mismatch")
            meta["integrity"] = checksum
            if metadata_only:
                return meta["files"], meta["exec_files"], commit
        if meta and fs.validate_no_link_ancestors(path).exists():
            raw = fs.read_bytes(path)
            fs.require(meta["sha256"] == fs.sha256_bytes(raw) and meta["commit"] == commit,
                       "Cached archive changed")
        else:
            raw = fetch(f"https://codeload.github.com/{repo}/tar.gz/{commit}")["data"]
        files, executable = unpack_archive(raw)
        for name, data in files.items():
            if name.split("/")[-1] == "SKILL.md":
                fs.require(data.decode().strip(), "Empty SKILL.md")
        info = dict(repo=repo, commit=commit, sha256=fs.sha256_bytes(raw), exec_files=executable,
                    files={p: fs.sha256_bytes(b) for p, b in files.items()})
        info["integrity"] = fs.digest(info)
        fs.require(not meta or meta == info, "Archive disagrees with pinned manifest")
        if not meta or not path.exists():
            fs.atomic_write_bytes(path, raw)
            fs.atomic_write_json(manifest, info)
        fs.ensure_single_hardlink(path)
        os.utime(path, None)
        # Keep at most eight compressed archives (40 MiB). Metadata survives eviction.
        archives = []
        for candidate in path.parent.glob("*.tar.gz"):
            if re.fullmatch(r"[a-f0-9]{64}\.tar\.gz", candidate.name):
                archives.append((fs.ensure_single_hardlink(candidate).st_mtime_ns, candidate))
        for _, stale in sorted(archives)[:-8]:
            stale.unlink(missing_ok=True)
        return info["files"] if metadata_only else files, executable, commit

    def tree(self, source, metadata_only=False):
        kind = source["type"]
        default_ref = "HEAD" if kind == "git" else "main"
        key = (kind, source.get("repo") or source.get("path"), source.get("ref", default_ref))
        key = (*key, metadata_only)
        if key not in self.loaded:
            if kind == "github":
                self.loaded[key] = self.github(*key[1:])
            elif kind == "git":
                self.loaded[key] = git_tree(source)
            else:
                files, modes = fs.scan_tree(Path(source["path"]))
                executable = [p for p, mode in modes.items() if os.name != "nt" and mode & 0o111]
                self.loaded[key] = files, executable, fs.digest({p: fs.sha256_bytes(b) for p, b in files.items()})
        files, executable, revision = self.loaded[key]
        prefix = source.get("subdir", "")
        prefix = prefix + "/" if prefix else ""
        return ({p[len(prefix):]: data for p, data in files.items() if p.startswith(prefix)},
                [p[len(prefix):] for p in executable if p.startswith(prefix)], revision)

    def templates(self, config):
        candidates = {}
        for source in config["templateSources"]:
            if source["type"] == "local":
                root = fs.canonical_no_link_path(source["path"]) / source.get("subdir", "")
                registry = fs.read_json(root / "registry.json")
                revision = fs.digest(registry)
            else:
                files, _, revision = self.tree(source)
                registry = fs.loads_strict_json(files["registry.json"].decode())
            fs.require(type(registry["schemaVersion"]) is int and registry["schemaVersion"] == 1,
                       "Invalid registry version")
            for name, row in registry["templates"].items():
                fs.identifier(name)
                output = row["output"]
                fs.portable(output)
                fs.require(not output.startswith("examples/"), "Example is not a template")
                data = fs.read_bytes(root / output) if source["type"] == "local" else files[output]
                template = dict(id=name, text=data.decode(), sections=fs.sections(row["sections"]),
                                source=source["id"], revision=revision, output=output,
                                optionalSkills=row.get("optionalSkills", []))
                fs.render_soul(None, dict(action="validate", template=template))
                candidates.setdefault(name, {})[source["id"]] = template
        overrides = config["templateOverrides"]
        fs.require(overrides.keys() <= candidates.keys(), "Unknown template override")
        selected = {}
        for name, rows in candidates.items():
            choice = overrides.get(name)
            if choice or len(rows) > 1:
                fs.require(choice and sorted(choice["from"]) == sorted(rows) and choice["use"] in rows,
                           "DUPLICATE_TEMPLATE_ID: " + name)
                winner = choice["use"]
            else:
                winner = next(iter(rows))
            selected[name] = dict(rows[winner], candidates=sorted(rows))
        return selected

    def packages(self, config, check=False):
        packages = {}
        for source in config["skillSources"]:
            light = check and source["type"] == "github"
            files, executable, revision = self.tree(source, light)
            if "SKILL.md" in files:
                fallback = Path(source.get("subdir") or source.get("path") or source["repo"]).name
                roots = {source.get("name", fallback): ""}
            else:
                roots = {p.split("/")[0]: p.split("/")[0] + "/" for p in files
                         if p.count("/") == 1 and p.endswith("/SKILL.md") and not p.startswith("examples/")}
            fs.require(roots, "No packages at source")
            for name, prefix in roots.items():
                fs.identifier(name)
                fs.require(name.casefold() not in {k.casefold() for k in packages}, "Duplicate skill")
                blobs = {p[len(prefix):]: data for p, data in files.items() if p.startswith(prefix)}
                intent = source.get("exec_files", [p[len(prefix):] for p in executable if p.startswith(prefix)])
                if light:
                    fs.unique_paths(blobs)
                    fs.require(set(intent) <= blobs.keys(), "Missing executable")
                    info = dict(files=blobs, exec_files=sorted(intent), content_sha256=fs.digest(blobs))
                else:
                    info = fs.package_info(blobs, intent)
                contract = source.get("contract", {})
                required = set(contract.get("requiredFiles", []))
                fs.require(required <= blobs.keys() and (not contract.get("strictFileSet")
                           or required == blobs.keys()), "Skill contract mismatch")
                packages[name] = (dict(package=info, revision=revision, source=source["id"],
                                       subdir=source.get("subdir", "") + "/" + prefix,
                                       forbid_global=contract.get("forbidGlobalCollision", False)), blobs)
        return packages


def difference(files, before):
    hashes = (before or {}).get("files", {})
    return {p: base64.b64encode(data).decode() for p, data in files.items()
            if fs.sha256_bytes(data) != hashes.get(p)}


def pack(message):
    raw = zlib.compress(common.canonical_json_bytes(message))
    fs.require(len(raw) <= 512 * 1024, "PTY payload over 512 KB, reduce package or use local source")
    return common.canonical_json_bytes(dict(compressed=base64.b64encode(raw).decode()))
