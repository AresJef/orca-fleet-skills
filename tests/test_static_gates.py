"""Repository contracts checked against the index and installed package trees."""
import ast
from graphlib import TopologicalSorter
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest
from urllib.parse import unquote, urlsplit

if __package__:
    from .sandbox import ROOT, backup, fleet, gov
else:
    from sandbox import ROOT, backup, fleet, gov

PACKAGES = (fleet.PACKAGE, gov.PACKAGE, backup.PACKAGE)
SEMVER = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-(?:0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*))*)?"
    r"(?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?"
)
STDLIB = set("""
argparse base64 concurrent contextlib copy ctypes dataclasses datetime errno fcntl gzip hashlib
importlib io itertools json msvcrt os pathlib platform queue re runpy shlex shutil signal sqlite3
ssl stat subprocess sys tarfile tempfile threading time types unicodedata urllib uuid zipfile zlib
""".split())


def load_time_nodes(node):
    """Include class bodies, decorators and defaults, but skip deferred function bodies."""
    yield node
    delayed = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
    for field, value in ast.iter_fields(node):
        if delayed and field == "body":
            continue
        if isinstance(value, ast.AST):
            yield from load_time_nodes(value)
        elif isinstance(value, list):
            for child in value:
                if isinstance(child, ast.AST):
                    yield from load_time_nodes(child)


def imports(nodes):
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                raise ValueError("Unexpected relative import")
            for alias in node.names:
                yield node.module + "." + alias.name
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute):
                name = func.attr
            elif isinstance(func, ast.Name):
                name = func.id
            else:
                continue
            if name not in ("import_module", "__import__"):
                continue
            target = node.args[0] if node.args else next(
                (kw.value for kw in node.keywords if kw.arg == "name"), None)
            if isinstance(target, ast.Constant) and isinstance(target.value, str):
                yield target.value


def object_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from object_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from object_keys(child)


def markdown_targets(text):
    fence = None
    for line in text.splitlines():
        if fence:
            closing = re.fullmatch(r" {0,3}(`+|~+)\s*", line)
            if closing and closing.group(1).startswith(fence):
                fence = None
            continue
        opening = re.match(r" {0,3}(`{3,}|~{3,})", line)
        if opening:
            fence = opening.group(1)
            continue
        definition = re.match(r"^\s{0,3}\[[^\]]+\]:\s*(<[^>]+>|\S+)", line)
        if definition:
            yield definition.group(1).strip("<>")
            continue
        for target in re.findall(r"\]\(\s*(<[^>]+>|[^\s)]+)", line):
            yield target.strip("<>")


def metadata(text):
    # The published subset uses two levels, plain names and JSON scalar values.
    result = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"(  )?([\w-]+):(?: (.+))?", line)
        if not match:
            raise ValueError(line)
        indent, key, raw = match.groups()
        parent = section if indent else result
        if key in parent:
            raise ValueError("Duplicate key " + key)
        if raw is None:
            section = parent[key] = {}
        elif key == "name":
            parent[key] = raw
        else:
            parent[key] = json.loads(raw)
    return result


class RepositoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        names = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
        cls.files = [ROOT / name for name in names if name]
        cls.trees = {p: ast.parse(p.read_bytes(), filename=str(p), feature_version=9)
                     for p in cls.files if p.suffix == ".py"}

    def test_no_drift(self):
        raw = subprocess.check_output([sys.executable, "-I", "-B", "tools/sync_shared.py",
                                       "--check", "--json"], cwd=ROOT)
        report = json.loads(raw)
        self.assertIs(report["ok"], True)
        self.assertEqual(report["changes"], [])
        self.assertEqual(report["errors"], [])

    def test_clean_sources(self):
        private = ["chi" + "ef", "/Use" + "rs/", "Resilio" + "Sync", "Macmini" + "-M4",
                   "MacBookAir" + "-M5", "MacBookPro" + "-M1"]
        for path in self.files:
            data = path.read_bytes()
            name = path.relative_to(ROOT).as_posix()
            self.assertNotIn(b"\r", data, name)
            for pattern in private:
                self.assertNotIn(pattern.casefold(), (name + data.decode()).casefold(), name)
            with self.subTest(file=name):
                backup.probe.scan_bytes(name, data)
            if path in self.trees and "tests" not in path.relative_to(ROOT).parts:
                self.assertFalse(any(isinstance(n, ast.Assert) for n in ast.walk(self.trees[path])), name)

    def test_import_boundaries(self):
        leaves = [ROOT / "shared" / name for name in ("_fleet_fs.py", "_fleet_common.py", "_orca_remote.py")]
        leaves.extend([gov.SCRIPTS / "_target_ops.py", gov.SCRIPTS / "_replace_self.py",
                       backup.SCRIPTS / "restore_bot.py", backup.SCRIPTS / "_obb/probe.py"])
        for path in leaves:
            for name in imports(ast.walk(self.trees[path])):
                self.assertIn(name.split(".")[0], STDLIB, (path, name))
        common = self.trees[ROOT / "shared/_fleet_common.py"]
        for name in imports(ast.walk(common)):
            self.assertNotIn("_fleet_fs", name.split("."))
        entry = self.trees[backup.SCRIPTS / "bot_backup.py"]
        for name in imports(load_time_nodes(entry)):
            self.assertIn(name.split(".")[0], STDLIB)
        for package in PACKAGES:
            scripts = package / "scripts"
            modules = {".".join(p.relative_to(scripts).with_suffix("").parts): tree
                       for p, tree in self.trees.items() if scripts in p.parents}
            self.assertTrue(modules)
            graph = TopologicalSorter()
            for module, tree in modules.items():
                graph.add(module)
                for name in imports(ast.walk(tree)):
                    if name.split(".")[0] in STDLIB or name == "tomllib":
                        continue
                    dependency = name if name in modules else name.rpartition(".")[0]
                    self.assertIn(dependency, modules, (module, name))
                    graph.add(module, dependency)
            self.assertEqual(set(graph.static_order()), set(modules))

    def test_exclusions(self):
        setup = (gov.PACKAGE / "references/setup-and-config.md").read_text(encoding="utf-8")
        for forbidden in ("### S7", "decode_rt06_wrapper", "_rt06.py"):
            self.assertNotIn(forbidden, setup)
        self.assertFalse(list(gov.PACKAGE.rglob("_rt06.py")))
        self.assertFalse(any(key.startswith("schedule") for key in gov.gov.COMMANDS))
        for path in backup.SCRIPTS.rglob("*.py"):
            self.assertNotRegex(path.read_text(encoding="utf-8"), r"(?i)v1|stateAllowlist|quarantine_review")
        forbidden = {"orcaapp", "model", "modelreasoningeffort", "reasoningeffort",
                     "effort", "thinking", "thinkinglevel"}
        for path in (fleet.PACKAGE / "assets").rglob("*.json"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("orca_app", text.casefold(), path)
            for key in object_keys(json.loads(text)):
                normalized = key.casefold().replace("_", "").replace("-", "")
                self.assertNotIn(normalized.removeprefix("default"), forbidden, (path, key))
        helper = (gov.SCRIPTS / "_replace_self.py").read_text(encoding="utf-8")
        self.assertTrue(helper.startswith("# <<<ORCA_FLEET_MANAGED:FLEET_FS_FRONT_START>>>"))
        _, marker, unique = helper.partition("# <<<ORCA_FLEET_MANAGED:FLEET_FS_FRONT_END>>>")
        self.assertTrue(marker)
        self.assertLessEqual(len(unique.splitlines()), 85)

    def test_semver(self):
        for version in ("1.0.0", "1.1.0", "0.0.1", "1.1.0-rc.1", "1.1.0+build.8",
                        "1.1.0-alpha.0+exp.sha", "1.1.0-01a+001"):
            self.assertIsNotNone(SEMVER.fullmatch(version), repr(version))
        for version in ("01.1.0", "1.01.0", "1.1.00", "１.１.０", "1.1.0\n", "1.1",
                        "1.1.0-01", "1.1.0-", "1.1.0+", "1.1.0-rc.01", "1.1.0+a..b"):
            self.assertIsNone(SEMVER.fullmatch(version), repr(version))

    def test_metadata_and_links(self):
        versions = set()
        docs = {ROOT / "README.md": ROOT, ROOT / "shared/first-run.md": ROOT}
        for package in PACKAGES:
            interface = metadata((package / "agents/openai.yaml").read_text(encoding="utf-8"))
            self.assertIs(interface["policy"]["allow_implicit_invocation"], False)
            self.assertIn("$" + package.name, interface["interface"]["default_prompt"])
            skill = package / "SKILL.md"
            text = skill.read_text(encoding="utf-8")
            self.assertLessEqual(sum(bool(line.strip()) for line in text.splitlines()), 65)
            self.assertTrue(text.startswith("---\n"))
            header = metadata(text.split("---\n", 2)[1])
            self.assertEqual(header["name"], package.name)
            version = header["metadata"]["version"]
            self.assertIsInstance(version, str)
            self.assertIsNotNone(SEMVER.fullmatch(version), (skill, version))
            versions.add(version)
            self.assertLessEqual(len(header["description"]), 220)
            for phrase in ("人工点名", "不授权写盘"):
                self.assertIn(phrase, header["description"])
            docs[skill] = package
            docs.update({p: package for p in (package / "references").glob("*.md")})
        self.assertEqual(len(versions), 1, versions)
        self.assertEqual(len(docs), 15)
        for doc, boundary in docs.items():
            for target in markdown_targets(doc.read_text(encoding="utf-8")):
                link = urlsplit(target)
                if link.scheme in ("https", "http", "mailto") or target.startswith("#"):
                    continue
                path = (doc.parent / unquote(link.path)).resolve()
                self.assertIn(boundary, path.parents, (doc, target))
                self.assertTrue(path.is_file(), (doc, target))
