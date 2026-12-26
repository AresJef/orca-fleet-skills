"""Offline backup, supervision and standalone recovery contracts."""
import base64
import hashlib
import builtins
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1]
SCRIPTS = PACKAGE / "scripts"
MOCKS = PACKAGE.parents[1] / "tests"
sys.path[:0] = [str(SCRIPTS), str(MOCKS)]
try:
    import mock_orca
    import bot_backup as cli
    import restore_bot as fs
    from _obb import config, engine, probe, storage
finally:
    del sys.path[:2]

LOCAL_KEYS = set("""
package install_mode config_path config_state blocked_reason os_platform host_timezone
orca_available current_worktree existing_workspaces installed_providers
""".split())


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def sensitive_files():
    encoded = base64.b64encode(hashlib.sha256(b"9").digest()[:24]).decode()
    hexadecimal = hashlib.sha256(b"1").hexdigest()[:40]
    return {
        "keys.yml": ("credentials:\n  repo: " + encoded).encode(),
        "settings.json": json.dumps({"apiKeysByService": {"repo": encoded}}).encode(),
        "webhook.env": ("export SIGNING_KEY=" + hexadecimal).encode(),
        "data.json": ('{"repo":"' + encoded + '","repo":"org/name"}').encode("utf-16"),
    }


def suppressed_run(identifier):
    return dict(id=identifier, status="skipped_precheck",
                precheckResult=dict(startedAt=1000, completedAt=3000, exitCode=1, timedOut=False, error=None))


def install_mock(db):
    state = mock_orca.scenario()
    state["hosts"] = state["hosts"][:1]
    state["bots"] = [dict(id=name, name=name) for name in ("alpha", "beta")]
    state["bot_ids"] = {"alpha": "alpha", "beta": "beta"}
    state["targets"] = dict(projectId="project", executionTargetId="target")
    state["targets"]["executionTargetType"] = "setup"
    return mock_orca.install(db, state)


class BackupTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.home = home = Path(sandbox.name).resolve()
        self.db = home / "mock.json"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ORCA_", "XDG_"))}
        env.update(HOME=str(home), USERPROFILE=str(home), TMPDIR=str(home),
                   TEMP=str(home), TMP=str(home), APPDATA=str(home / "app"),
                   LOCALAPPDATA=str(home / "local"), XDG_CONFIG_HOME=str(home / "cfg"),
                   XDG_STATE_HOME=str(home / "state"), ORCA_USER_DATA_PATH=str(home / "data"))
        env.update(install_mock(self.db))
        environment = patch.dict(os.environ, env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.bots = home / ".orca/bots"
        for name in ("alpha", "beta"):
            bot = self.bots / name
            write(bot / "bot.json", dict(id=name, name=name))
            (bot / "SOUL.md").write_bytes(name.encode())
            (bot / "AGENTS.md").write_bytes(b"managed")
            write(bot / "state/ignored", {"value": "excluded"})
            write(bot / "skills/tool", "tool")
        self.alpha = self.bots / "alpha"
        self.root = home / "backup"
        self.ctx = config.context(cli.parse(["status"]))
        self.part = config.partition(self.ctx, self.root)
        self.table = self.root / "status.json"
        self.last = self.part / "last-run.json"
        self.wal = self.part / "pending-commit.json"

    def call(self, *args, data=None, rc=0, script=SCRIPTS / "bot_backup.py"):
        proc = subprocess.run([sys.executable, "-I", "-B", "-S", script, *args],
                              input=json.dumps(data) if data is not None else "",
                              text=True, capture_output=True, timeout=45, cwd=self.home)
        self.assertEqual(proc.returncode, rc, (args, proc.stdout, proc.stderr))
        return json.loads(proc.stdout)

    def apply(self, *args, data=None, rc=0, **options):
        plan = self.call(*args, data=data, rc=rc, **options)
        return self.call(*args, "--apply", "--expect-plan-sha", plan["plan_sha256"],
                         data=data, rc=rc, **options)

    def configure(self, **fields):
        return self.apply("setup-apply", "--patch-stdin",
                          data=dict(backupRoot=str(self.root), **fields))

    def local(self, state):
        result = self.call("discover", "--local-only", rc=int(state == "blocked"))
        self.assertEqual(set(result), LOCAL_KEYS)
        self.assertEqual(result["installed_providers"], ["fixture"])
        self.assertEqual(result["config_state"], state)
        self.assertEqual(bool(result["blocked_reason"]), state == "blocked")

    def archive(self, slug):
        snap = read(self.table)["bots"][slug]["snapshots"][0]
        return self.root / "snapshots" / snap["name"]

    def request(self):
        args = cli.parse(["backup"])
        args.expect_plan_sha = engine.main(args)[1]["plan_sha256"]
        args.apply = True
        return args

    def test_discovery_and_switch_under_run_lock(self):
        self.local("absent")
        hosts = [dict(kind="environment", id="host-remote", platform="linux")]
        result = self.call("discover", "--survey-stdin", data=dict(hosts=hosts))
        self.assertEqual(result["hosts"], hosts)
        self.call("discover", "--survey-stdin", data=dict(bots=[]), rc=1)
        self.assertFalse(any(c["args"][0] == "terminal" for c in read(self.db)["calls"]))
        self.configure()
        self.local("ready")
        self.assertIsNone(self.call("status")["status"])
        overlay = self.ctx.config_dir / "overrides.json"
        write(overlay, dict(offlineGraceHours=84))
        original = overlay.read_bytes()
        change = self.configure(offlineGraceHours=24)
        self.assertFalse(change["scope_boundary_changed"])
        self.assertEqual(change["overrides_shadowed_keys"], ["offlineGraceHours"])
        self.assertEqual(read(self.ctx.config_location)["offlineGraceHours"], 24)
        self.assertEqual(overlay.read_bytes(), original)
        new = dict(backupRoot=str(self.home / "new"))
        command = ["setup-apply", "--patch-stdin"]
        plan = self.call(*command, data=new)
        self.assertTrue(plan["scope_boundary_changed"])
        with fs.KernelFileLock("run", self.root):
            result = self.call(*command, "--apply", "--expect-plan-sha",
                               plan["plan_sha256"], data=new, rc=1)
        self.assertEqual(result["error"], "OLD_ROOT_BUSY")
        self.assertEqual(read(self.ctx.config_location)["backupRoot"], str(self.root))
        self.ctx.config_location.unlink()
        write(self.wal, {})
        self.local("blocked")
        self.assertEqual(self.call(*command, data=new, rc=1)["error"], "PENDING_COMMIT")

    def test_root_conflicts_do_not_probe_unowned_paths(self):
        ignored = [self.root / name for name in (".archive", ".sync", "unrelated")]
        for path in ignored:
            write(path / "status.json.!sync", {})
        names = ["status.json.!sync", "README.md.conflict", "tools.sync-conflict-host",
                 "snapshots (conflicted copy)", "latest.conflict"]
        for name in names:
            (self.root / name).touch()
        accesses = []

        def record(operation, path):
            if isinstance(path, (str, bytes, os.PathLike)):
                candidate = Path(os.fsdecode(path))
                if any(item == candidate or item in candidate.parents for item in ignored):
                    accesses.append((operation, candidate))

        class WatchedEntry:
            # DirEntry metadata may come from the enumeration cache or a native
            # syscall. Neither route necessarily goes through Python's os.stat.
            def __init__(self, entry):
                self.entry = entry
                self.name = entry.name
                self.path = entry.path

            def __fspath__(self):
                return self.path

            def stat(self, *, follow_symlinks=True):
                record("entry.stat", self.path)
                return self.entry.stat(follow_symlinks=follow_symlinks)

            def is_dir(self, *, follow_symlinks=True):
                record("entry.is_dir", self.path)
                return self.entry.is_dir(follow_symlinks=follow_symlinks)

            def is_file(self, *, follow_symlinks=True):
                record("entry.is_file", self.path)
                return self.entry.is_file(follow_symlinks=follow_symlinks)

            def is_symlink(self):
                record("entry.is_symlink", self.path)
                return self.entry.is_symlink()

            def inode(self):
                record("entry.inode", self.path)
                return self.entry.inode()

        class WatchedScan:
            def __init__(self, entries):
                self.entries = entries

            def __enter__(self):
                self.entries.__enter__()
                return self

            def __exit__(self, *exc):
                return self.entries.__exit__(*exc)

            def close(self):
                self.entries.close()

            def __iter__(self):
                return self

            def __next__(self):
                return WatchedEntry(next(self.entries))

        def monitor(module, method):
            function = getattr(module, method)
            operation = "os." + method if module is os else module.__name__ + "." + method

            def watched(path, *args, **kwargs):
                record(operation, path)
                result = function(path, *args, **kwargs)
                if operation == "os.scandir":
                    return WatchedScan(result)
                return result

            return watched

        with contextlib.ExitStack() as stack:
            for module, methods in [(os, "stat lstat listdir scandir open"), (builtins, "open"),
                                    (io, "open"), (Path, "stat lstat open iterdir")]:
                for method in methods.split():
                    stack.enter_context(patch.object(module, method, monitor(module, method)))
            self.assertEqual(fs.scan_root_conflicts(self.root), sorted(names))
            with self.assertRaisesRegex(ValueError, "ROOT_SYNC_CONFLICT"):
                storage.inspect(self.root, "global:fixture")
            for name in names:
                (self.root / name).unlink()
            self.assertEqual(storage.inspect(self.root, "global:fixture")[0], "empty")
        self.assertEqual(accesses, [])

    def test_claim_staging_and_foreign_writer(self):
        self.configure()
        self.root.mkdir()
        for name in ("latest", "snapshots"):
            folder = self.root / name
            folder.mkdir()
            self.assertEqual(self.call("backup", rc=1)["error"], "MISSING_STATUS_TABLE")
            folder.rmdir()
        args = self.request()
        self.assertEqual(list(self.root.iterdir()), [])
        moves = []
        replace = os.replace

        def record(source, target, **kwargs):
            if Path(target).parent == self.root:
                moves.append((Path(source).parent, Path(target).name))
            return replace(source, target, **kwargs)

        with patch.object(os, "replace", record):
            self.assertEqual(engine.main(args)[0], 0)
        stage = self.root / "tools/.obb-staging"
        self.assertEqual(set(moves), {(stage, "status.json"), (stage, "README.md")})
        self.assertEqual(stage.stat().st_dev, self.root.stat().st_dev)
        (stage / "debris").touch()
        fs.check_root(self.root)
        self.apply("backup")
        self.assertEqual(list(stage.iterdir()), [])
        write(self.table, dict(read(self.table), writer_identity="global:other"))
        self.assertEqual(self.call("backup", rc=2)["error"], "WRITER_CONFLICT")

    def test_v2_includes_only_five_roots_and_accepts_ai_metadata(self):
        self.assertEqual(probe.ROOTS, ("SOUL.md", "MEMORY.md", "memory", "skills", "config"))
        self.configure()
        for invalid in (dict(schemaVersion=1), dict(stateAllowlist=[]), dict(quarantine_review=True)):
            self.call("setup-apply", "--patch-stdin", data=invalid, rc=1)
        metadata = dict(max_tokens=512, maxTokens=128, prompt_tokens=1, total_tokens=3,
                        require_password=False, secrets=[], credentials={})
        write(self.alpha / "config/model.json", metadata)
        write(self.alpha / "memory/item", "entry")
        (self.alpha / "MEMORY.md").touch()
        self.assertEqual(self.apply("backup")["alerts"], [])
        bundle, files = fs.read_archive(self.archive("alpha"))
        self.assertEqual(bundle["schemaVersion"], 2)
        self.assertEqual({name.split("/")[0] for name in files}, set(probe.ROOTS))
        self.assertEqual(json.loads(files["config/model.json"]), metadata)
        calls = [row["args"][:4] for row in read(self.db)["calls"]]
        self.assertIn(["bot", "tools", "--bot", "alpha"], calls)
        schema = bundle["tools"]["tools"][0]["parameters"]["properties"]
        self.assertEqual(schema["max_tokens"], {"type": "integer"})

    def test_source_and_controller_independently_reject_credentials(self):
        self.configure()
        item = self.alpha / "config/item.bin"
        item.parent.mkdir()
        marker = "sk-" + "1234567890"
        samples = [marker.encode(), json.dumps({"auth": [{"password": marker}]}).encode("utf-16"),
                   br'{"to\u006ben":12345678,"token":false}',
                   br'{"a":[{"x":"sk-\u0031234567890"}],"a":"safe"}']
        settings = config.views(self.ctx)["effective"]
        cases = [(sample, "SECRET_DETECTED") for sample in samples]
        cases.append((b"\0" + marker.encode(), "BINARY_FILE_BLOCKED"))
        for sample, code in cases:
            with self.subTest(sample=sample):
                item.write_bytes(sample)
                with self.assertRaisesRegex(ValueError, f"^{code}$"):
                    probe.freeze("alpha", "alpha", [], False)
                with patch.object(probe, "scan_bytes"):
                    frozen = probe.freeze("alpha", "alpha", [], False)
                with patch.object(probe, "freeze", return_value=frozen):
                    batch, alerts = engine.collect_host(
                        dict(id="local", kind="local"), [dict(id="alpha", name="alpha", slug="alpha")],
                        settings, dict(bots={}), self.root, False, None)
                self.assertEqual(batch, {})
                self.assertEqual(alerts, [dict(code=code, slug="alpha")])
        for payload, code in cases:
            item.write_bytes(payload)
            result = self.apply("backup", rc=10)
            self.assertEqual(result["alerts"], [dict(code=code, slug="alpha")])
            self.assertEqual(result["collected"], ["beta"])
            self.assertNotIn(marker, json.dumps(result))
            self.assertNotIn("12345678", json.dumps(result["alerts"]))
            _, files = fs.read_archive(self.archive("beta"))
            for content in files.values():
                self.assertNotIn(payload, content)
            self.assertEqual(set(read(self.table)["bots"]), {"beta"})
            self.assertFalse((self.root / "latest/alpha").exists())
            self.assertEqual(list((self.root / "snapshots").iterdir()), [self.archive("beta")])

    def test_prune_revalidates_retained_archive_per_bot(self):
        self.configure(retention=dict(keepLast=1, maxSnapshots=1))
        self.apply("backup")
        old = {name: self.archive(name) for name in ("alpha", "beta")}
        for name in old:
            (self.bots / name / "SOUL.md").write_bytes(b"revision")
        args = self.request()
        publish = fs.atomic_write_json

        def interrupt(path, *values, **options):
            publish(path, *values, **options)
            if path == self.table:
                raise KeyboardInterrupt

        with patch.object(fs, "atomic_write_json", interrupt), self.assertRaises(KeyboardInterrupt):
            engine.main(args)
        self.assertTrue(self.wal.exists())
        self.assertTrue(all(path.exists() for path in old.values()))
        retained = self.archive("alpha")
        original = retained.read_bytes()
        retained.write_bytes(original[:40])
        for damaged in (True, False):
            alerts = []
            with fs.KernelFileLock("root", self.root):
                storage.replay(self.root, self.wal, config.writer(self.ctx), alerts)
            expected = [dict(code="RETAINED_ARCHIVE_UNVERIFIED", slug="alpha")] if damaged else []
            self.assertEqual(alerts, expected)
            self.assertEqual(self.wal.exists(), damaged)
            self.assertEqual(old["alpha"].exists(), damaged)
            self.assertFalse(old["beta"].exists())
            if damaged:
                retained.write_bytes(original)

    def test_crash_before_archive_prevents_catchup_shortcut(self):
        self.configure()
        self.apply("backup")
        (self.alpha / "SOUL.md").write_bytes(b"next")
        args = self.request()
        with patch.object(storage, "make_archive", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.main(args)
        self.assertIsNone(read(self.last)["last_run"]["finished_at"])
        self.assertFalse(self.wal.exists())
        self.assertIn("alpha", self.apply("backup", "--catchup-only")["collected"])
        self.assertEqual((self.root / "latest/alpha/SOUL.md").read_bytes(), b"next")
        self.assertTrue(self.call("backup", "--catchup-only", rc=42)["shortcut"])

    def test_bot_schedule(self):
        installed = self.alpha / "skills" / PACKAGE.name
        shutil.copytree(PACKAGE / "scripts", installed / "scripts")
        shutil.copytree(PACKAGE / "assets", installed / "assets")
        script = installed / "scripts/bot_backup.py"
        self.assertEqual(self.call("discover", "--local-only", script=script)["install_mode"], "bot")
        self.apply("setup-apply", "--patch-stdin", data=dict(backupRoot=str(self.root)), script=script)
        result = self.apply("schedule", "--bot", "alpha", "--enable-after-verify", script=script)
        row = read(self.db)["automations"][result["receipt"]["id"]]
        self.assertEqual(row["bot"]["botId"], "alpha")
        self.assertIs(row["enabled"], True)

    def test_resume_checks_ownership_before_reverting(self):
        self.configure()
        disabled = self.apply("schedule", "--provider", "fixture", "--workspace", "here")
        row = read(self.db)["automations"][disabled["receipt"]["id"]]
        self.assertIs(row["enabled"], False)
        for field in ("prompt", "rrule", "agentId", "executionTargetId"):
            live = dict(row)
            calls = []

            def route(argv):
                calls.append(argv[1:])
                if argv[1] == "edit":
                    live["enabled"] = argv[-1] == "--enabled"
                    live[field] = "drift"
                return dict(automation=dict(live))

            with self.subTest(field=field), patch.object(engine, "run", route):
                result = engine.resume(row)
                owned = field in ("prompt", "rrule")
                self.assertEqual(result["status"], "disabled_reverted" if owned else "outcome_unknown")
                edits = [call[-1] for call in calls if call[0] == "edit"]
                self.assertEqual(edits, ["--enabled", "--disabled"] if owned else ["--enabled"])
                self.assertEqual(calls[-1], ["show", row["id"]])
                self.assertIs(live["enabled"], not owned)

    def test_supervised_precheck_keeps_cursor_until_prior_run_settles(self):
        self.configure()
        self.apply("backup")
        command = ["schedule", "--provider", "fixture", "--workspace", "here"]
        identifier = self.apply(*command)["receipt"]["id"]
        result = self.apply(*command, "--enable-after-verify", "--name", "Renamed")
        self.assertEqual(result["receipt"]["id"], identifier)
        self.assertEqual(list(read(self.db)["automations"]), [identifier])
        pre = ["precheck", "--expected-mode", "global", "--binding-id", result["binding_id"],
               "--expect-scope-sha", result["scope_sha"]]
        ledger = read(self.last)
        ledger["recent_receipts"][identifier] = [dict(ok=True, finished_at=2)]
        ledger["reconcile_cursors"][identifier] = "previous"
        write(self.last, ledger)
        for status, rc in [("running", 42), ("failed", 1)]:
            state = read(self.db)
            state["runs"] = [suppressed_run("recent"), dict(id="prior", status=status),
                             dict(id="previous", status="completed")]
            write(self.db, state)
            self.assertIs(self.call(*pre, rc=rc)["verified"], rc == 42)
            ledger = read(self.last)
            run_id = ledger["last_run"]["run_id"]
            receipt = read(self.ctx.state_dir / "precheck-runs" / (run_id + ".json"))
            self.assertEqual(receipt["run_id"], run_id)
            self.assertEqual(receipt["last_run_path"], str(self.last))
            if status == "running":
                self.assertEqual(ledger["reconcile_cursors"][identifier], "previous")
            else:
                self.assertEqual(ledger["last_run"]["alerts"][0]["code"], "UNVERIFIED_SCHEDULED_RUN")
        self.assertTrue(self.call(*pre, rc=42)["verified"])

    def test_pagination_limit(self):
        ledger = dict(reconcile_cursors={"job": "old"}, recent_receipts={"job": [dict(ok=True, finished_at=2)]})
        alerts = []
        pages = []

        def page(argv):
            self.assertEqual(argv[:6], ["automations", "runs", "--id", "job", "--limit", "20"])
            if pages:
                self.assertEqual(argv[6:], ["--cursor", str(len(pages))])
            rows = [suppressed_run(f"{len(pages)}-{n}") for n in range(20)]
            pages.append(rows)
            return dict(runs=rows, nextCursor=str(len(pages)))

        with patch.object(engine, "run", page):
            engine.reconcile("job", ledger, alerts)
        self.assertEqual(len(pages), 10)
        self.assertEqual(sum(map(len, pages)), 200)
        self.assertEqual(alerts, [dict(code="RECONCILE_CURSOR_EVICTED", automation_id="job")])

    def test_crash_and_timeout_close_only_recorded_handles(self):
        self.configure()
        worker = self.home / "worker.py"
        worker.write_text(f"""import json
from pathlib import Path
import sys
import time

state = Path({str(self.part)!r})
run_id = sys.argv[sys.argv.index("--run-id") + 1]
receipt = state.parent.parent / "precheck-runs" / (run_id + ".json")
receipt.parent.mkdir(parents=True, exist_ok=True)
receipt.write_text(json.dumps(dict(run_id=run_id, last_run_path=str(state / "last-run.json"))))
active = state / "active-sessions" / (run_id + ".json")
active.parent.mkdir(parents=True, exist_ok=True)
active.write_text(json.dumps([["remote", "owned"]]))
time.sleep(float(sys.argv[1]))
sys.exit(7)
""", encoding="utf-8")
        popen = subprocess.Popen
        for delay in (0, 30):
            processes = []
            state = read(self.db)
            state["terminals"] = {key: dict(handle=key, hostId="remote") for key in ("owned", "other")}
            write(self.db, state)

            def launch(argv, **opts):
                if "--internal-precheck-worker" not in argv:
                    return popen(argv, **opts)
                child = popen([*argv[:3], worker, str(delay), *argv[4:]], **opts)
                processes.append(child)
                return child

            with patch.object(cli, "WORK_SECONDS", 2), patch.object(subprocess, "Popen", launch):
                self.assertEqual(cli.supervise(cli.parse(["precheck"]), ["precheck"]), 1)
            self.assertEqual(len(processes), 1)
            self.assertIsNotNone(processes[0].poll())
            self.assertEqual(processes[0].returncode == 7, delay == 0)
            self.assertEqual(set(read(self.db)["terminals"]), {"other"})
            self.assertEqual(list((self.part / "active-sessions").iterdir()), [])

    def standalone(self):
        folder = self.home / "alone"
        folder.mkdir()
        script = folder / "restore_bot.py"
        shutil.copyfile(SCRIPTS / script.name, script)
        self.assertEqual(list(folder.iterdir()), [script])
        return script

    def test_standalone_digest_force_and_managed_files(self):
        self.configure()
        self.apply("backup")
        (self.root / fs.STAGING_REL / "debris").touch()
        script = self.standalone()
        target = self.home / "restored"
        command = ["--source", self.archive("alpha"), "--target", target]
        locks = set(self.ctx.lock_root.iterdir())
        plan = self.call(*command, "--dry-run", script=script)
        self.assertFalse(target.exists())
        self.assertEqual(set(self.ctx.lock_root.iterdir()), locks)
        self.assertEqual(list(script.parent.iterdir()), [script])
        write(target / "bot.json", dict(id="alpha"))
        result = self.call(*command, "--apply", "--expect-plan-sha", plan["restore_plan_sha"],
                           rc=2, script=script)
        self.assertEqual(result["error"], "PLAN_CHANGED")
        for name in fs.MANAGED_FILES:
            write(target / name, dict(id="beta"))
        before = {name: (target / name).read_bytes() for name in fs.MANAGED_FILES}
        self.assertEqual(self.call(*command, script=script, rc=1)["error"], "BOT_IDENTITY_MISMATCH")
        plan = self.call(*command, "--force", "--dry-run", script=script)
        result = self.call(*command, "--force", "--apply", "--expect-plan-sha",
                           plan["restore_plan_sha"], script=script)
        self.assertTrue(result["applied"])
        self.assertEqual((target / "SOUL.md").read_bytes(), b"alpha")
        self.assertEqual({name: (target / name).read_bytes() for name in fs.MANAGED_FILES}, before)

    def test_standalone_reverse_restore_preserves_third_value(self):
        self.configure()
        self.apply("backup")
        spec = importlib.util.spec_from_file_location("isolated_restore", self.standalone())
        restore = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(restore)
        target = self.home / "target"
        bundle, files = restore.read_archive(self.archive("alpha"))
        paths = restore.plan_restore_paths(bundle["files"], target)
        soul = target / "SOUL.md"
        (target / "skills").mkdir(parents=True)
        original = restore.atomic_write_bytes
        for third in (False, True):
            soul.write_bytes(b"X")
            before = {name: restore.fingerprint(path) for name, path in paths.items()}

            def interrupt(path, *args, **kwargs):
                if path == target / "skills/tool":
                    self.assertEqual(soul.read_bytes(), b"alpha")
                    if third:
                        soul.write_bytes(b"Z")
                    raise OSError("interrupted")
                original(path, *args, **kwargs)

            with patch.object(restore, "atomic_write_bytes", interrupt):
                with self.assertRaisesRegex(ValueError if third else OSError,
                                            "THIRD_VALUE" if third else "interrupted"):
                    restore.restore_files(target, paths, before, bundle, files)
            self.assertEqual(soul.read_bytes(), b"Z" if third else b"X")

    def test_standalone_automations_only_verifies_each_disabled_creation(self):
        self.configure()
        state = read(self.db)
        for key in ("first", "second"):
            state["automations"][key] = dict(
                id=key, name=key, bot=dict(botId="alpha", runsIn="new", resultsTo="chat"),
                timezone="UTC", rrule="FREQ=DAILY", prompt="Inspect " + str(self.alpha))
        write(self.db, state)
        self.apply("backup")
        state = read(self.db)
        state.update(automations={}, calls=[])
        write(self.db, state)
        script = self.standalone()
        target = self.home / "restored"
        write(target / "bot.json", dict(id="alpha", name="alpha"))
        command = ["--source", self.root / "latest/alpha", "--target", target, "--automations-only"]
        plan = self.call(*command, "--dry-run", script=script)
        self.assertEqual(len(plan["actions"]), 2)
        self.call(*command, "--apply", "--expect-plan-sha", plan["restore_plan_sha"], script=script)
        state = read(self.db)
        self.assertEqual(len(state["automations"]), 2)
        calls = [row["args"] for row in state["calls"] if row["args"][1] != "list"]
        self.assertEqual([row[1] for row in calls], ["create", "show"] * 2)
        for create, show in zip(calls[::2], calls[1::2]):
            self.assertIn("--disabled", create)
            row = state["automations"][show[2]]
            self.assertEqual(row["name"], create[create.index("--name") + 1])
            self.assertIs(row["enabled"], False)
        self.assertEqual(list(target.iterdir()), [target / "bot.json"])
        self.assertEqual(self.call(*command, script=script)["actions"], [])

    def test_secret_context_and_public_coordinates(self):
        for name, data in sensitive_files().items():
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "SECRET_DETECTED"):
                probe.scan_bytes(name, data)
        fields = dict(repo="AresJef/orca-bot-templates", ref=hashlib.sha1(b"revision").hexdigest(),
                      hostMcpWorkspaceKey="12345678-90ab-cdef-abcd-123456789000")
        probe.scan_bytes("public.json", json.dumps(fields).encode())
        for key, value in fields.items():
            with self.assertRaisesRegex(ValueError, "SECRET_DETECTED"):
                probe.scan_bytes("private.json", json.dumps({"credentials": {key: value}}).encode())

    def test_active_profile_index(self):
        self.assertEqual(probe.active_profile(), "local-default")
        index = self.home / "data/orca-profile-index.json"
        write(self.alpha / "bot.json", dict(id="alpha", name="alpha", profileId="current"))
        write(index, dict(activeProfileId="other"))
        with self.assertRaisesRegex(ValueError, "BOT_IDENTITY_MISMATCH"):
            probe.locate("alpha", "alpha")
        index.write_bytes(b'{"activeProfileId":"other","activeProfileId":"current"}')
        with self.assertRaises(ValueError):
            probe.active_profile()
        write(index, dict(activeProfileId="current"))
        self.assertEqual(probe.locate("alpha", "alpha"), self.alpha)

    def test_global_targets_and_default_zone(self):
        self.configure()
        state = read(self.db)
        folder = dict(state["worktrees"][1], id="folder", identity=dict(key="alias"),
                      projectId=None, projectHostSetupId=None, repoId="folder")
        state["worktrees"].append(folder)
        for flag, value in (("--repo", "repo"), ("--project", "project"), ("--workspace", "alias")):
            state["automations"] = {}
            if flag == "--workspace":
                state["targets"] = dict(projectId=None, executionTargetId="local", executionTargetType="local")
            write(self.db, state)
            for pin in self.part.glob("schedule-*.json"):
                pin.unlink()
            with patch.dict(os.environ, TZ=":Europe/Paris"):
                result = self.apply("schedule", "--provider", "fixture", flag, value, "--enable-after-verify")
            self.assertEqual(result["receipt"]["status"], "enabled_verified")
            self.assertEqual(result["options"]["timezone"], "Europe/Paris")
            state = read(self.db)
            commands = [c["args"] for c in state["calls"]]
            self.assertIn(["agent", "installed"], [args[:2] for args in commands])
            create = [args for args in commands if args[:2] == ["automations", "create"]][-1]
            self.assertIn("--disabled", create)
            if flag == "--workspace":
                self.assertEqual(create[create.index(flag) + 1], "id:folder")

    def test_supervisor_early_error_codes(self):
        self.configure()
        result = self.apply("schedule", "--provider", "fixture", "--workspace", "here", "--enable-after-verify")
        args = ["precheck", "--expected-mode", "global", "--expect-scope-sha", result["scope_sha"], "--binding-id"]
        self.assertEqual(self.call(*args, "bad", rc=1), dict(verified=False, error="BINDING_MISMATCH"))
        with fs.KernelFileLock("run", self.root):
            self.assertEqual(self.call(*args, result["binding_id"], rc=1), dict(verified=False, error="RUN_LOCK_BUSY"))

    def test_precheck_window_and_failure_receipts(self):
        row = suppressed_run("run")
        receipt = dict(ok=True, finished_at=2)
        self.assertTrue(engine.verified_run(row, [receipt]))
        self.assertFalse(engine.verified_run(row, [receipt, receipt]))
        for changes in (dict(exitCode=0), dict(timedOut=True), dict(error="failed"),
                        dict(startedAt=2500), dict(completedAt=1500)):
            invalid = dict(row, precheckResult=dict(row["precheckResult"], **changes))
            self.assertFalse(engine.verified_run(invalid, [receipt]))
        reported = dict(row, status="completed", precheckResult=dict(row["precheckResult"], exitCode=0))
        self.assertTrue(engine.verified_run(reported, [dict(receipt, ok=False)]))
        self.assertFalse(engine.verified_run(reported, []))

    def test_static_file_and_directory_conflicts(self):
        self.configure()
        self.apply("backup")
        folder = self.root / "latest/alpha"
        before = read(self.table)["bots"]["alpha"]
        for suffix in fs.CONFLICT_SUFFIXES:
            for directory in (True, False):
                with self.subTest(suffix=suffix, directory=directory):
                    item = folder / ("copy" + suffix.upper() + "-device")
                    witness = item / "payload" if directory else item
                    witness.parent.mkdir(exist_ok=True)
                    witness.write_bytes(b"unique")
                    (self.bots / "beta/SOUL.md").write_bytes(item.name.encode())
                    args = cli.parse(["backup", "--dry-run"])
                    rc, plan = engine.main(args)
                    self.assertEqual(rc, 10)
                    self.assertEqual(plan["alerts"], [dict(code="MIRROR_SYNC_CONFLICT", slug="alpha")])
                    rc, result = engine.main(cli.parse(["backup", "--apply", "--expect-plan-sha",
                                                        plan["plan_sha256"]]))
                    self.assertEqual((rc, result["collected"]), (10, ["beta"]))
                    self.assertEqual(read(self.table)["bots"]["alpha"], before)
                    self.assertEqual(witness.read_bytes(), b"unique")
                    witness.unlink()
                    if directory:
                        item.rmdir()
