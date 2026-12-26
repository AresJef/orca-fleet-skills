"""Offline regression tests for the standalone sources and package synchronizer."""
import ast
import hashlib
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unicodedata
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SYNC = ROOT / "tools/sync_shared.py"


def load(file):
    spec = importlib.util.spec_from_file_location(file.stem, file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fs = load(ROOT / "shared/_fleet_fs.py")
common = load(ROOT / "shared/_fleet_common.py")
remote = load(ROOT / "shared/_orca_remote.py")
rt = load(ROOT / "shared/_rt06.py")
mock_orca = load(ROOT / "tests/mock_orca.py")


class TemporaryCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.scenario = self.root / "scenario.json"
        env = mock_orca.install(self.scenario)
        env.update(HOME=str(self.root), USERPROFILE=str(self.root),
                   XDG_STATE_HOME=str(self.root / "state"), LOCALAPPDATA=str(self.root / "local"),
                   APPDATA=str(self.root / "roaming"))
        installed = patch.dict(os.environ, env)
        installed.start()
        self.addCleanup(installed.stop)

    def state(self):
        return json.loads(self.scenario.read_bytes())

    def configure(self, **changes):
        mock_orca.install(self.scenario, dict(mock_orca.scenario(), **changes))


OPS, GOV, BACKUP = "orca-fleet-ops", "orca-bot-governance", "orca-bot-backup"
FULL, FRONT, CLI = "FLEET_FS_FULL", "FLEET_FS_FRONT", "ORCA_CLI_MIN"


def slot(key):
    prefix = f"# <<<ORCA_FLEET_MANAGED:{key}_"
    return (prefix + "START>>>\n" + prefix + "END>>>\n").encode()


class SyncTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        shared = self.root / "shared"
        shutil.copytree(ROOT / "shared", shared)
        (shared / "first-run.md").write_bytes(b"first run\n")
        self.ops, self.gov, self.backup = [self.root / "skills" / pkg / "scripts"
                                           for pkg in (OPS, GOV, BACKUP)]
        self.copy = self.ops / "_shared/_fleet_common.py"
        self.restore = self.backup / "restore_bot.py"
        self.targets = {self.gov / "_target_ops.py": slot(FULL),
                        self.gov / "_replace_self.py": slot(FRONT),
                        self.restore: slot(FULL) + b"# private\n" + slot(CLI),
                        self.backup / "_obb/probe.py": slot(FRONT)}
        for file, content in self.targets.items():
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content)
        self.docs = []
        for scripts, name in ((self.ops, "setup-wizard"), (self.gov, "setup-and-config"),
                              (self.backup, "setup-and-schedule")):
            file = scripts.parent / "references" / (name + ".md")
            file.parent.mkdir(parents=True)
            file.write_bytes(b"<!-- <<<ORCA_FLEET_MANAGED:FIRST_RUN_MD_START>>> -->\n"
                             b"<!-- <<<ORCA_FLEET_MANAGED:FIRST_RUN_MD_END>>> -->\n")
            self.docs.append(file)

    def cli(self, *args, code=0):
        result = subprocess.run([sys.executable, "-I", "-B", SYNC, "--root", self.root, *args],
                                capture_output=True, text=True, cwd=self.root, timeout=15)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout[:500])
        self.assertFalse(result.stderr)
        return result.stdout

    def test_sync_and_standalone_exec(self):
        self.assertIn("missing", self.cli("--sync", "--dry-run"))
        self.assertFalse(self.copy.exists())
        self.assertEqual(self.restore.read_bytes(), self.targets[self.restore])
        self.cli("--sync")
        self.assertTrue(json.loads(self.cli("--check", "--json"))["ok"])
        self.assertFalse(self.cli("--sync", "--dry-run"))
        for doc in self.docs:
            self.assertIn(b"\nfirst run\n", doc.read_bytes())
        for folder, extras in ((self.ops, {"_fleet_fs.py", "_rt06.py"}),
                               (self.gov, set()), (self.backup, {"_rt06.py"})):
            shared = folder / "_shared"
            self.assertEqual({p.name for p in shared.iterdir()},
                             {"_fleet_common.py", "_orca_remote.py", "__init__.py"} | extras)
            for file in shared.glob("_*.py"):
                if file.name != "__init__.py":
                    self.assertEqual(file.read_bytes(), (self.root / "shared" / file.name).read_bytes())
        for file, initial in self.targets.items():
            data = file.read_bytes()
            namespace = {}
            exec(compile(data, str(file), "exec"), namespace)
            self.assertIn("acquire_bot_lock", namespace)
            self.assertEqual("atomic_write_bytes" in namespace, slot(FULL) in initial)
            self.assertEqual("resolve_orca_bin" in namespace, file == self.restore)
            for node in ast.walk(ast.parse(data)):
                if isinstance(node, ast.ImportFrom):
                    self.assertEqual(node.level, 0)
                    self.assertIn(node.module, {"pathlib", "ctypes"})
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertIn(alias.name, "ctypes hashlib json os re stat sys tempfile threading "
                                      "time unicodedata msvcrt fcntl shutil subprocess".split())
        self.assertIn(b"# private\n", self.restore.read_bytes())

    def test_drift_diff_missing_and_unexpected(self):
        self.cli("--sync")
        original = self.copy.read_bytes()
        modified = b"!" + original[1:]
        self.copy.write_bytes(modified)
        report = self.cli("--check", code=1)
        for data in (modified, original):
            self.assertIn(hashlib.sha256(data).hexdigest(), report)
        self.assertIn("--- actual\n+++ expected\n@@", report)
        self.assertEqual(self.copy.read_bytes(), modified)
        self.copy.write_bytes(b"broken\n" * 100)
        self.assertEqual(len(self.cli("--check", code=1).splitlines()), 41)
        self.copy.unlink()
        self.assertIn("missing", self.cli("--check", code=1))
        self.assertFalse(self.copy.exists())
        self.cli("--sync")
        for name in ("_rt06.py", "_fleet_fs.py", "private.py", "__pycache__/hidden.py"):
            extra = self.gov / "_shared" / name
            extra.parent.mkdir(exist_ok=True)
            extra.touch()
            self.assertIn(str(extra), self.cli("--check", code=1))
            extra.unlink()

    def test_managed_names_across_script_trees(self):
        self.cli("--sync")
        business = self.gov / "_obg/actions.py"
        business.parent.mkdir()
        business.write_bytes(b"# business logic\n")
        (self.ops / "patrol.py").touch()
        self.cli("--check")
        for path in (self.gov / "_rt06.py", self.gov / "_obg/_rt06.py",
                     self.gov / "_fleet_fs.py", self.backup / "_fleet_fs.py",
                     self.gov / "_shared/_rt06.py", self.ops / "_FLEET_COMMON.PY",
                     self.backup / "_obb/_Orca_Remote.py", self.gov / "_obg/deep/_Fleet_FS.Py"):
            with self.subTest(path=path):
                path.parent.mkdir(exist_ok=True)
                shutil.copyfile(self.root / "shared" / path.name.lower(), path)
                before = {file: file.stat().st_mtime_ns for file in self.root.rglob("*")}
                report = json.loads(self.cli("--check", "--json", code=1))
                self.assertEqual(report["errors"], [f"Unexpected shared entry: {path}"])
                self.assertEqual(before, {file: file.stat().st_mtime_ns for file in self.root.rglob("*")})
                self.cli("--check", "--pkg", GOV if self.ops in path.parents else OPS)
                path.unlink()
        self.cli("--check")
        link = business.parent / "linked"
        link.symlink_to(self.ops, target_is_directory=True)
        self.assertIn(str(link), self.cli("--check", "--pkg", GOV, code=1))

    def test_line_endings_only(self):
        self.cli("--sync")
        original = self.copy.read_bytes()
        for data in (original[:-1], original.replace(b"\n", b"\r\n")):
            self.copy.write_bytes(data)
            report = json.loads(self.cli("--check", "--json", code=1))
            self.assertEqual(report["changes"][0]["diff"], ["Line endings or final newline differ."])

    def test_markers_and_lf(self):
        self.cli("--sync")
        original = self.restore.read_bytes()
        start, end = slot(CLI).splitlines(keepends=True)
        for broken in (original.replace(start, b""), original + start, original + end,
                       original.replace(start, b" " + start), end + original.replace(end, b""),
                       original.replace(end, b"\t" + end), original + b"\r\n"):
            self.restore.write_bytes(broken)
            self.assertIn(str(self.restore), self.cli("--check", code=1))
            self.cli("--sync", code=1)
            self.assertEqual(self.restore.read_bytes(), broken)
        self.restore.write_bytes(original)
        source = self.root / "shared/_fleet_fs.py"
        clean = source.read_bytes()
        for broken in (clean + slot(FULL), clean + slot(FRONT), clean.replace(b"\n", b"\r\n")):
            source.write_bytes(broken)
            self.cli("--check", code=1)
            self.cli("--sync", code=1)

    def test_links(self):
        self.cli("--sync")
        for path in (self.copy, self.restore, self.root / "shared/_fleet_fs.py",
                     self.gov / "_shared", self.root / "shared"):
            moved = path.with_suffix(".real")
            path.rename(moved)
            path.symlink_to(moved, target_is_directory=moved.is_dir())
            self.assertIn("Link or reparse", self.cli("--check", code=1))
            self.cli("--sync", code=1)
            path.unlink()
            moved.rename(path)

    def test_fragment_drift_and_source_markers(self):
        self.cli("--sync")
        for path in [*self.docs, *self.targets]:
            original = path.read_bytes()
            path.write_bytes(original.replace(b"\n", b"\n# drift\n", 1))
            self.assertIn(str(path), self.cli("--check", code=1))
            self.cli("--sync")
            self.assertEqual(path.read_bytes(), original)
        source = self.root / "shared/_orca_remote.py"
        source.write_bytes(b" " + source.read_bytes())
        self.assertIn("Invalid markers", self.cli("--check", code=1))

    def test_stage_filters(self):
        (self.root / "shared/first-run.md").unlink()
        self.restore.unlink()
        args = ("--pkg", OPS, "--pkg", GOV, "--skip-docs")
        self.cli("--sync", *args)
        self.cli("--check", *args)
        self.assertFalse((self.backup / "_shared").exists())
        self.assertIn("first-run.md", self.cli("--check", "--pkg", OPS, code=1))
        self.assertIn("restore_bot.py", self.cli("--check", "--skip-docs", code=1))
        self.assertIn("first-run.md", self.cli("--check", code=1))


class FilesystemTests(TemporaryCase):
    def test_portability_and_links(self):
        file = self.root / "file"
        file.touch()
        link = self.root / "link"
        link.symlink_to(file)
        self.assertTrue(fs.is_link_or_reparse(link))
        os.link(file, self.root / "hard")
        with self.assertRaises(ValueError):
            fs.ensure_single_hardlink(file)
        for attrs in (dict(st_file_attributes=0x400), dict(st_reparse_tag=0x9000101A)):
            with patch.object(os, "lstat", return_value=SimpleNamespace(st_mode=0, **attrs)):
                self.assertTrue(fs.is_link_or_reparse(file))
        for tag in (0x9000001A, 0x9000101A, 0x80000021):
            self.assertTrue(fs.detect_cloud_placeholder(SimpleNamespace(st_reparse_tag=tag)))
        self.assertFalse(fs.detect_cloud_placeholder(file.stat()))
        for value in ("../x", "a/CON.txt", "LPT1", "com¹.log", "a:b", "a.", "a ", "x\x01", "a\\.."):
            with self.assertRaises(ValueError, msg=value):
                fs.validate_portable_relpath(value)
        self.assertEqual(fs.validate_portable_relpath("a/b"), Path("a/b"))
        self.assertTrue(fs.paths_overlap(self.root, file))
        self.assertFalse(fs.paths_overlap(file, self.root / "file2"))

    def test_lock_order_and_process_contention(self):
        locks = self.root / "locks"
        run, bot, root = [fs.KernelFileLock(kind, self.root, lock_root=locks)
                          for kind in ("run", "bot", "root")]
        with run, bot, root:
            script = """
import runpy, sys, errno
lock = runpy.run_path(sys.argv[1])['KernelFileLock']('bot', sys.argv[2], lock_root=sys.argv[3])
try:
    lock.acquire()
except OSError as exc:
    sys.exit(0 if exc.errno in (errno.EACCES, errno.EAGAIN) else 2)
sys.exit(1)
"""
            subprocess.run([sys.executable, "-I", "-B", "-c", script, fs.__file__, self.root, locks],
                           check=True, timeout=5)
        with root, self.assertRaises(fs.LockOrderError):
            bot.acquire()
        with bot, self.assertRaises(fs.LockOrderError):
            run.acquire()
        for lock in (run, bot, root):
            self.assertEqual(lock.path.read_bytes(), b"\0")

    def test_pending_intent_across_copies(self):
        peer = load(Path(fs.__file__))
        locks = self.root / "locks"
        with fs.acquire_bot_lock(self.root, lock_root=locks) as lock:
            path = fs.write_pending_intent(lock, tx_id="tx", manifest_path="manifest",
                                           live_path="live", old_path="old")
        self.assertRegex(path.name, r"^bot_[0-9a-f]{16}\.pending\.json$")
        with self.assertRaisesRegex(peer.BotPendingIntentError, "BOT_PENDING_INTENT_PRESENT") as raised:
            peer.acquire_bot_lock(self.root, lock_root=locks)
        self.assertEqual(raised.exception.manifest_path, "manifest")
        self.assertIn("rename old to live", str(raised.exception))
        with peer.acquire_bot_lock(self.root, lock_root=locks, allow_pending_intent=True) as lock:
            peer.clear_pending_intent(lock)
        with fs.acquire_bot_lock(self.root, lock_root=locks):
            self.assertFalse(path.exists())

    def test_json_staging_and_sharing_violation(self):
        for invalid in ('{"x":1,"x":2}', "NaN", "Infinity", "-Infinity", "1e999"):
            with self.assertRaises(ValueError):
                fs.loads_strict_json(invalid)
        staging = self.root / "stage"
        staging.mkdir()
        file = self.root / "target"
        fs.atomic_write_bytes(file, b"initial", staging_dir=staging)
        real_stat = os.stat

        def different_volume(path, *args, **kwargs):
            if path == staging:
                return SimpleNamespace(st_dev=-1)
            return real_stat(path, *args, **kwargs)

        with patch.object(os, "stat", different_volume), self.assertRaisesRegex(ValueError, "volume"):
            fs.atomic_write_bytes(file, b"bad", staging_dir=staging)
        self.assertEqual(file.read_bytes(), b"initial")
        replace = os.replace
        error = PermissionError()
        error.winerror = 32
        attempts = []

        def transient(source, target):
            attempts.append(source)
            if len(attempts) < 3:
                raise error
            replace(source, target)

        with patch.object(os, "replace", transient), patch.object(time, "sleep") as sleep:
            fs.atomic_write_bytes(file, b"done", staging_dir=staging)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [.05, .1])
        self.assertEqual(file.read_bytes(), b"done")
        self.assertFalse(list(staging.iterdir()))


class CommonTests(TemporaryCase):
    def test_bot_identity(self):
        home = self.root / "Café"
        bot = self.root / unicodedata.normalize("NFD", "CAFÉ") / ".orca/bots/demo"
        script = bot / "skills/pkg/scripts/main.py"
        script.parent.mkdir(parents=True)
        identity = bot / "bot.json"
        env = {"HOME": str(home), "USERPROFILE": str(home)}

        def resolve():
            return common.resolve_runtime_context("pkg", script, fs=fs, env=env)

        with patch.object(sys, "platform", "darwin"):
            for value in (None, b"{", b"{}", b'{"id":" "}'):
                if value:
                    identity.write_bytes(value)
                with self.assertRaisesRegex(common.FleetIdentityError, "SELF_BOT_IDENTITY_CORRUPT"):
                    resolve()
            identity.write_bytes(b'{"id":"self"}')
            context = resolve()
            self.assertEqual((context.install_mode, context.self_bot_id), ("bot", "self"))
            self.assertEqual(context.config_dir, bot / "config/pkg")
            identity.rename(bot / "other")
            identity.symlink_to(bot / "other")
            with self.assertRaisesRegex(common.FleetIdentityError, "SELF_BOT_IDENTITY_CORRUPT"):
                resolve()

    def test_zip_and_platform_roots(self):
        archive = self.root / "pkg.zip"
        archive.touch()
        script = archive / "scripts/main.py"
        env = {key: os.environ[key] for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                                                 "XDG_STATE_HOME")}
        env["XDG_CONFIG_HOME"] = str(self.root / "cfg")
        real_stat = Path.stat

        def checked_stat(path, *args, **kwargs):
            self.assertNotIn(archive, path.parents)
            return real_stat(path, *args, **kwargs)

        for name, config, state in (("nt", "roaming", "local"), ("posix", "cfg", "state")):
            platform_os = Mock(wraps=os)
            platform_os.name = name
            with patch.object(common, "os", platform_os), patch.object(Path, "stat", checked_stat):
                context = common.resolve_runtime_context("pkg", script, fs=fs, env=env)
                self.assertIsNone(context.install_root)
                self.assertEqual(context.install_mode, "global")
                self.assertEqual(context.config_dir, self.root / config / "pkg")
                self.assertEqual(context.state_dir, self.root / state / "pkg")
        with self.assertRaisesRegex(ValueError, "Absolute"):
            common.resolve_runtime_context("pkg", script, fs=fs, state_dir="relative", env=env)

    def test_disjoint_roots(self):
        keys = ("config_dir", "state_dir", "install_root", "backup_root")
        roots = {key: self.root / ("prefix" + str(i)) for i, key in enumerate(keys)}
        common.validate_external_paths(**roots, home=self.root, fs=fs)
        for first, second in itertools.combinations(keys, 2):
            for a, b in (("a", "a"), ("a", "a/b"), ("a/b", "a")):
                values = dict(roots, **{first: self.root / a, second: self.root / b})
                with self.assertRaisesRegex(ValueError, "disjoint", msg=str(values)):
                    common.validate_external_paths(**values, home=self.root, fs=fs)

    def test_config_layers(self):
        defaults = dict(scope=dict(ids=[], mode="default"), limit=4)
        base = dict(scope=dict(ids=[1, 2]))
        overrides = dict(scope=dict(mode="override"), limit=1)
        fs.atomic_write_json(self.root / "config.json", base)
        file = self.root / "overrides.json"
        fs.atomic_write_json(file, overrides)
        original = file.read_bytes()
        result = common.load_effective_config(self.root, defaults, fs=fs)
        self.assertEqual(result["effective"], dict(scope=dict(ids=[1, 2], mode="override"), limit=1))
        updated, masks = common.apply_config_patch(result["base_config"], dict(scope=dict(ids=[3]), limit=None),
                                                   allowed_keys=defaults, overrides=result["overrides"])
        self.assertEqual(updated, dict(scope=dict(ids=[3]), limit=None))
        self.assertEqual(masks, ["limit"])
        self.assertEqual(result["base_config"], base)
        self.assertEqual(file.read_bytes(), original)
        for changes, masks, keys in ((dict(scope=None), overrides, ["scope"]),
                                     (base, dict(scope=None), ["scope.ids"]),
                                     (base, dict(scope={}), [])):
            self.assertEqual(common.apply_config_patch(base, changes, overrides=masks)[1], keys)
        with self.assertRaises(ValueError):
            common.apply_config_patch(base, dict(scope=dict(private=1)))
        fs.atomic_write_json(file, dict(private=True))
        with self.assertRaises(ValueError):
            common.load_effective_config(self.root, defaults, fs=fs)
        self.assertTrue(common.compute_scope_boundary_changed(base, updated))
        self.assertFalse(common.compute_scope_boundary_changed(defaults, dict(reversed(list(defaults.items())))))

    def test_local_payload_and_survey(self):
        fields = set("package install_mode config_path config_state blocked_reason os_platform host_timezone "
                     "orca_available current_worktree existing_workspaces installed_providers".split())
        args = dict(package=OPS, install_mode="global", config_path=self.root)
        for state in ("absent", "ready", "blocked"):
            reason = "pending" if state == "blocked" else None
            payload = common.build_local_only_payload(**args, config_state=state, blocked_reason=reason)
            self.assertEqual(set(payload), fields)
            self.assertEqual(payload["config_state"], state)
            self.assertEqual(payload["blocked_reason"], reason)
        for state, reason in (("unknown", None), ("ready", "error"), ("blocked", None)):
            with self.assertRaises(ValueError):
                common.build_local_only_payload(**args, config_state=state, blocked_reason=reason)
        valid = dict(hosts=[dict(id="local", kind="local")])
        self.assertEqual(common.validate_survey_projection(valid), valid)
        for value in (dict(hosts=[dict(id="x", kind="ssh")]), dict(hosts=['{"id":"x"}']),
                      dict(selected_hosts=['{"id":"x"}']), dict(unknown=1),
                      dict(hosts=[dict(id="x", kind="local", raw="private")])):
            with self.assertRaises(ValueError):
                common.validate_survey_projection(value)

    def test_http_redirects_and_statuses(self):
        url = "https://one.test/path"
        hosts = {"one.test", "two.test"}

        def response(code, location=""):
            return HTTPError(url, code, "fixture", {"Location": location, "Retry-After": "8"},
                             io.BytesIO(b"body"))

        with patch("urllib.request.build_opener") as build:
            request = build.return_value.open
            request.side_effect = [response(302, "/next"), response(307, "https://two.test/"),
                                   response(304)]
            result = common.http_fetch_url(url, allowed_hosts=hosts, token="token", etag="etag")
            self.assertEqual((result["status"], result["data"]), (304, b""))
            calls = [call.args[0] for call in request.call_args_list]
            self.assertEqual([item.get_header("Authorization") for item in calls],
                             ["Bearer token", "Bearer token", None])
            self.assertEqual(calls[1].full_url, "https://one.test/next")
            request.side_effect = [response(301, "https://two.test/"), response(302, "https://bad.test")]
            with self.assertRaisesRegex(ValueError, "Untrusted"):
                common.http_fetch_url(url, allowed_hosts=hosts)
            for code in (403, 429):
                request.side_effect = [response(code)]
                result = common.http_fetch_url(url, allowed_hosts=hosts)
                self.assertEqual((result["status"], result["retry_after"]), (code, "8"))


class RemoteTests(TemporaryCase):
    @unittest.skipUnless(os.name == "posix", "requires a POSIX shim")
    def test_shim_with_spaces(self):
        executable = self.root / "python with 'spaces'"
        executable.symlink_to(sys.executable)
        with patch.object(sys, "executable", str(executable)):
            self.configure()
        self.assertEqual(remote.select_host_worktree("remote host"), "id:here")
        self.assertIn("remote host", self.state()["calls"][0]["args"])

    def test_discovery_routing_and_resolution(self):
        with patch.dict(os.environ, {key: "test" for key in remote.INHERITED_ROUTING_ENV_VARS}):
            hosts = remote.discover_hosts()
            self.assertEqual([(row["id"], row["platform"]) for row in hosts],
                             [("local", "darwin"), ("remote", "windows")])
            self.assertEqual(remote.list_host_bots("remote"), [dict(id="bot", hostId="local")])
            self.assertEqual(remote.select_host_worktree("remote"), "id:here")
        calls = self.state()["calls"]
        self.assertEqual([call["args"] for call in calls], [
            ["host", "list", "--json"], ["host", "name", "--environment", "remote", "--json"],
            ["bot", "list", "--environment", "remote", "--json"],
            ["worktree", "list", "--environment", "remote", "--json"]])
        for call in calls:
            self.assertEqual(call["env"], {"ORCA_CLI_COMMAND": os.environ["ORCA_CLI_COMMAND"]})
        with patch.object(shutil, "which", return_value=None) as which, self.assertRaises(FileNotFoundError):
            remote.resolve_orca_bin({"ORCA_CLI_COMMAND": "missing"})
        which.assert_called_once_with("missing", path=None)
        with patch.object(sys, "platform", "linux"), patch.object(shutil, "which", return_value="/usr/bin/orca"):
            with self.assertRaises(FileNotFoundError):
                remote.resolve_orca_bin({"ORCA_TERMINAL_HANDLE": "x"})

    def test_conpty_and_scoped_cleanup(self):
        self.configure(ansi=True, wrap=True)
        tracker = remote.RemoteSessionTracker()
        handle = tracker.create("remote")
        self.assertFalse(tracker.close("local", handle))
        self.assertFalse(tracker.close("remote", handle + "-other"))
        self.assertFalse(any("close" in item["args"] for item in self.state()["calls"]))
        remote.run_orca_routed(["terminal", "send", "--terminal", handle, "--text", "a" * 1201],
                               environment="remote")
        text, cursor = remote.read_terminal_strict("remote", handle, 0)
        self.assertEqual(text, "\n".join(["a" * 80] * 15 + ["a"]))
        self.assertEqual(remote.read_terminal_strict("remote", handle, cursor), ("", cursor))
        self.assertTrue(tracker.close_all()["verified_clean"])
        self.assertFalse(self.state()["terminals"])
        self.assertEqual(remote.strip_ansi_conpty("\x1b]0;title\x07ok\r"), "ok")

    def test_cursor_rejections(self):
        with self.assertRaises(ValueError):
            remote.read_terminal_strict("remote", "t", False)
        for fields in (dict(nextCursor=True), dict(latestCursor=False), dict(truncated=True),
                       dict(nextCursor=0), dict(oldestCursor=1), dict(limited=True)):
            term = dict(dict(nextCursor=1, latestCursor=1, tail=["x"]), **fields)
            self.configure(terminals={"t": dict(hostId="remote", text="x")},
                           faults={"1": dict(result=dict(terminal=term))})
            with self.assertRaises(RuntimeError, msg=str(fields)):
                remote.read_terminal_strict("remote", "t", 0)


class TransportTests(TemporaryCase):
    """Run the real interpreter protocol over local pipes behind mock terminals."""
    def setUp(self):
        super().setUp()
        self.sent = []
        self.process = None
        self.probe = None
        self.addCleanup(self.stop_server)

        def send(session, line):
            if line.startswith("sh -c "):
                path = sys.executable.encode()
                self.probe = session.nonce + "OK" + remote._b64(path) + "." + remote._hash(path)
            elif self.process is None:
                command = shlex.split(line)
                self.assertEqual(command[:6], [sys.executable, "-I", "-B", "-S", "-u", "-c"])
                self.process = subprocess.Popen(command, cwd=self.root, text=True,
                                                env=dict(os.environ, TMPDIR=str(self.root),
                                                         TEMP=str(self.root), TMP=str(self.root)),
                                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            else:
                self.assertLessEqual(len(line.encode()), 480)
                self.sent.append(line)
                self.process.stdin.write(line + "\n")
                self.process.stdin.flush()

        for obj, name, replacement in ((remote.RemoteHostSession, "_send", send),
                                       (remote, "read_terminal_strict", self.read)):
            patched = patch.object(obj, name, replacement)
            patched.start()
            self.addCleanup(patched.stop)

    def stop_server(self):
        if self.process is not None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
                raise
            finally:
                self.process.stdout.close()
            self.assertEqual(self.process.returncode, 0)
            self.process = None
            self.assertFalse(list(self.root.glob("orca-*")))

    def read(self, environment, handle, cursor, *, timeout, until=None):
        if until is None:
            return "", cursor
        if self.probe:
            line, self.probe = self.probe, None
            return line, cursor + 1
        lines = []
        for _ in range(110):
            line = self.process.stdout.readline()
            self.assertTrue(line, "unexpected server exit")
            lines.append(line)
            if len(line.rstrip()) < 76 and until("".join(lines)):
                return "".join(lines), cursor + len(lines)
        self.fail("incomplete protocol frame")

    def test_memory_zip(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("__main__.py", "import sys; print(sys.argv[1], sys.stdin.read())")
        result = remote.run_memory_zip_dispatch("remote", "linux", archive.getvalue(),
                                                args=["hello"], stdin=b"world")
        self.assertEqual(result.strip(), b"hello world")
        self.assertTrue(self.sent[0].startswith("ZIP "))
        self.assertEqual(self.sent[-1], "Q")

    def test_governance_transaction(self):
        script = b"""
import json, sys, os
print(json.dumps(dict(json.load(sys.stdin), pid=os.getpid(), path=__file__)))
"""
        with remote.RemoteHostSession("remote", "linux", script) as session:
            first = session.request("begin", tx_id="tx")
            status = session.tx_status("tx")
            self.assertEqual(status["op"], "tx_status")
            self.assertEqual(status["tx_id"], "tx")
            self.assertEqual(status["pid"], first["pid"])
            self.assertEqual(status["path"], first["path"])
            self.assertEqual(Path(status["path"]).name, "_target_ops.py")
        self.assertTrue(session.cleanup["verified_clean"])
        self.assertFalse(Path(status["path"]).exists())
        self.assertEqual(sum(line.startswith("GOV ") for line in self.sent), 1)

    def test_diskless_pages_and_limit(self):
        script = b"""
import sys
if __file__ != '<stdin>':
    raise RuntimeError('unexpected disk fallback')
sys.stdout.buffer.write(b'x' * int(sys.stdin.read()))
""" + b"#" * 1200
        limit = 16 * 1024 * 1024
        with remote.RemoteHostSession("remote", "linux") as session:
            session.upload("MEM", script)
            self.assertEqual(session.call(str(limit).encode()), b"x" * limit)
            self.assertEqual(sum(line.startswith("P ") for line in self.sent), (limit + 5699) // 5700)
            with self.assertRaisesRegex(RuntimeError, "operation failed"):
                session.call(str(limit + 1).encode())
            self.assertFalse(any(line.startswith("FILE ") for line in self.sent))
            self.assertFalse(list(self.root.glob("orca-*")))

    def test_explicit_fallback(self):
        result = remote.run_diskless_stdin_paged("remote", "linux", b"print(__file__)",
                                                 use_temp_script=True)
        self.assertTrue(self.sent[0].startswith("FILE "))
        self.assertEqual(Path(result.decode().strip()).name, "probe.py")


class ScheduleTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.spec = rt.PackageScheduleSpec("ops", 1, 1, 0, 1, 4, 5)
        self.script = self.root / "O'Neil $HOME ` ‘测试’ file.py"
        self.plan = dict(python_exe=sys.executable, script_path=str(self.script),
                         subcmd=self.spec.subcmd, binding_id="binding", scope_sha="a" * 64,
                         expected_mode="global", outer_hard_limit=4,
                         shell="powershell" if os.name == "nt" else "sh", extra_flags=[])
        self.options = dict(spec=self.spec, command=rt.build_rt06_wrapper(**self.plan),
                            name="fixture", prompt="test", rrule="FREQ=DAILY", timezone="UTC",
                            provider="provider", workspace="id:here")

    def schedule(self, **changes):
        return rt.create_and_verify_schedule(remote.run_orca_routed, **dict(self.options, **changes))

    def test_budgets_and_scope(self):
        backup = rt.PackageScheduleSpec("backup", 1, 1, 1, 1, 5, 6)
        self.assertEqual(backup.subcmd, "precheck")
        for values in (("ops", 1, 1, 1, 1, 5, 6), ("backup", 1, 1, 0, 1, 5, 6),
                       ("backup", 1, 1, -1, 1, 5, 6), ("ops", 1, 1, 0, 1, 3, 6),
                       ("ops", 1, 1, 0, 1, 4, 4)):
            with self.assertRaises(ValueError, msg=str(values)):
                rt.PackageScheduleSpec(*values)
        fields = dict(canonical_python=sys.executable, canonical_script=str(self.script),
                      config_dir="cfg", state_dir="state", lock_root="lock",
                      installer_scope="user", expected_mode="global")
        digest = rt.compute_scope_sha(**fields)
        self.assertEqual(digest, common.compute_plan_sha256(fields))
        self.assertNotEqual(digest, rt.compute_scope_sha(**dict(fields, state_dir="new")))
        for key in ("retention", "selected_hosts", "policy"):
            with self.assertRaises(TypeError):
                rt.compute_scope_sha(**fields, **{key: "changed"})
        with self.assertRaises(ValueError):
            rt.compute_scope_sha(**fields, writer_identity="local", canonical_backup_root="root")

    def test_wrapper_roundtrip_and_tamper(self):
        for shell in ("sh", "powershell"):
            fields = dict(self.plan, shell=shell, extra_flags=["--config-dir", str(self.script)])
            command = rt.build_rt06_wrapper(**fields)
            self.assertEqual(rt.decode_rt06_wrapper(command), fields)
            if shell == "powershell":
                self.assertIn("-EncodedCommand ", command)
            with self.assertRaises(ValueError):
                rt.decode_rt06_wrapper(command + " ")
            wrong = rt.build_rt06_wrapper(**dict(fields, outer_hard_limit=5))
            with self.assertRaisesRegex(ValueError, "Invalid schedule plan"):
                self.schedule(command=wrong)
        self.assertFalse(self.state()["calls"])

    @unittest.skipUnless(os.name == "posix", "requires a POSIX process group")
    def test_posix_supervisor(self):
        command = rt.build_rt06_wrapper(**dict(self.plan, outer_hard_limit=1))
        pid_file = self.root / "pid"
        for source, expected in (("raise SystemExit(42)", 1), ("raise SystemExit(9)", 0),
                                 ("import os,time; open('pid','w').write(str(os.getpid())); time.sleep(20)", 0)):
            self.script.write_text(source, encoding="utf-8")
            start = time.monotonic()
            result = subprocess.run(["sh", "-c", command], cwd=self.root, timeout=6)
            self.assertEqual(result.returncode, expected)
            self.assertLess(time.monotonic() - start, 6)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)

    def test_disabled_and_enabled(self):
        self.assertEqual(self.schedule()["status"], "disabled_verified")
        self.assertEqual(self.actions(), ["create", "show"])
        self.assertEqual(rt.inspect_schedules(remote.run_orca_routed)[0]["decoded"], self.plan)
        self.configure()
        command = rt.build_rt06_wrapper(**dict(self.plan, expected_mode="bot"))
        result = self.schedule(command=command, bot="fixture-bot", bot_id="bot", provider=None,
                               workspace=None, enable_after_verify=True)
        self.assertEqual(result["status"], "enabled_verified")
        self.assertEqual(self.actions(), ["create", "show", "edit", "show"])
        self.assertTrue(self.state()["automations"][result["id"]]["enabled"])

    def actions(self):
        return [item["args"][1] for item in self.state()["calls"]]

    def test_ownership_conflicts(self):
        for changes in (dict(id="other"), dict(agentId="foreign"), dict(bot={"botId": "foreign"}),
                        dict(workspaceId="other"), dict(executionTargetId="other"),
                        dict(precheck={"command": "third"})):
            with self.subTest(changes=changes):
                self.configure(faults={"4": dict(row=changes)})
                self.assertEqual(self.schedule(enable_after_verify=True)["status"], "outcome_unknown")
                self.assertEqual(self.actions(), ["create", "show", "edit", "show"])
        self.configure(faults={"2": dict(drop=["prompt"])})
        self.assertEqual(self.schedule(enable_after_verify=True)["status"], "outcome_unknown")
        self.assertEqual(self.actions(), ["create", "show"])

    def test_lost_receipt_and_reverification(self):
        lost = dict(fail=True)
        cases = [
            ({"1": dict(lost=True)}, "outcome_unknown", []),
            ({"3": dict(lost=True)}, "enabled_verified", ["show"]),
            ({"4": lost, "5": dict(row=dict(id="foreign"))}, "outcome_unknown", ["show", "show"]),
            ({"4": lost}, "disabled_reverted", ["show", "show", "edit", "show"]),
            ({"4": lost, "5": lost}, "disabled_reverted", ["show", "show", "edit", "show"]),
            ({"4": dict(row=dict(prompt="drift")), "5": dict(lost=True)},
             "disabled_reverted", ["show", "edit", "show"]),
            ({"4": lost, "7": lost}, "outcome_unknown", ["show", "show", "edit", "show"]),
        ]
        for faults, status, tail in cases:
            with self.subTest(faults=faults):
                self.configure(faults=faults)
                result = self.schedule(enable_after_verify=True)
                self.assertEqual(result["status"], status)
                self.assertEqual(self.actions(), ["create", "show", "edit"] + tail if tail else ["create"])
                if "edit" in tail:
                    self.assertIn("--disabled", self.state()["calls"][-2]["args"])
                    self.assertFalse(self.state()["automations"][result["id"]]["enabled"])

    def test_incomplete_inventory_and_timeout(self):
        for flag in (dict(truncated=True), dict(orphanCount=1)):
            self.configure(**flag)
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                rt.inspect_schedules(remote.run_orca_routed)
        self.configure(faults={"1": dict(delay=5)})
        with self.assertRaises(subprocess.TimeoutExpired):
            remote.run_orca_routed(["automations", "list"], timeout=.5)
