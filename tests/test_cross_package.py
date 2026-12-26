"""Installed combinations and kernel resources shared across package boundaries."""
from contextlib import ExitStack
import hashlib
import itertools
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

if __package__:
    from .sandbox import Sandbox, backup, fleet, gov
else:
    from sandbox import Sandbox, backup, fleet, gov

PYTHON = [sys.executable, "-I", "-B"]
ENTRIES = [(fleet.PACKAGE, "fleet_ops.py", "setup-scan"),
           (gov.PACKAGE, "gov.py", "setup scan"),
           (backup.PACKAGE, "bot_backup.py", "discover")]


class SurveyTests(Sandbox):
    def test_installed_subsets(self):
        case = self.fixture(backup.BackupTests)
        os.environ.update(fleet.install(case.db))
        state = backup.read(case.db)
        state["bots"][0].update(specialty="private-marker", extra="raw-marker")
        backup.write(case.db, state)
        scratch = case.home / "scratch"
        scratch.mkdir()
        os.environ.update(TEMP=str(scratch), TMP=str(scratch), TMPDIR=str(scratch))
        for mode, count in itertools.product(("bot", "global"), range(1, 4)):
            folder = (case.alpha if mode == "bot" else case.home / ".agents") / "skills"
            for group in itertools.combinations(ENTRIES, count):
                with self.subTest(mode=mode, packages=[p.name for p, _, _ in group]), ExitStack() as cleanup:
                    projection = None
                    for index, (package, script, scan) in enumerate(group):
                        target = folder / package.name
                        shutil.copytree(package, target, ignore=shutil.ignore_patterns("tests"))
                        cleanup.callback(shutil.rmtree, target)
                        entry = target / "scripts" / script
                        start = len(backup.read(case.db)["calls"])
                        local = case.call(*scan.split(), "--local-only", script=entry)
                        self.assertEqual(set(local), backup.LOCAL_KEYS)
                        self.assertEqual((local["package"], local["install_mode"], local["config_state"]),
                                         (package.name, mode, "absent"))
                        local_calls = backup.read(case.db)["calls"]
                        self.assertNotIn(["host", "list"], [c["args"][:2] for c in local_calls[start:]])
                        flags = ["--survey-stdin"] if projection else []
                        result = case.call(*scan.split(), *flags, data=projection, script=entry)
                        added = backup.read(case.db)["calls"][len(local_calls):]
                        discoveries = [c for c in added if c["args"][:2] == ["host", "list"]]
                        self.assertEqual(len(discoveries), 0 if projection else 1, (package.name, discoveries))
                        for marker in ("specialty", "private-marker", "raw-marker"):
                            self.assertNotIn(marker, json.dumps([local, result]))
                        if package == fleet.PACKAGE:
                            projection = result["survey_projection"]
                        elif package == gov.PACKAGE:
                            if projection:
                                self.assertEqual(result["survey"], projection)
                            projection = result["survey"]
                        elif projection:
                            fields = ("id", "kind", "platform", "online", "machineName")
                            expected = [{k: row[k] for k in fields if k in row} for row in projection["hosts"]]
                            self.assertEqual(result["hosts"], expected)
                        if index == 0 and count > 1:
                            # Only the in-memory survey knows this peer. Rediscovery cannot reproduce it.
                            projection["hosts"].append(dict(id="host-peer", kind="environment",
                                                            platform="linux", online=True))
                        if count == 1:
                            for bad in (dict(bots=[]), dict(hosts=[dict(kind="local", id="local",
                                                                        specialty="private-marker")])):
                                case.call(*scan.split(), "--survey-stdin", data=bad, script=entry, rc=1)
                        self.assertEqual(list(scratch.iterdir()), [])


class PhysicalLocks(Sandbox):
    def setUp(self):
        self.b = b = self.fixture(backup.BackupTests)
        self.live = b.alpha / "skills/tool"
        self.live.unlink()
        gov.write(self.live / "SKILL.md", "old")
        self.state = ["--state-dir", b.home / "alternate"]
        b.configure()
        b.apply("backup")
        self.restore = b.standalone()
        self.args = ["--source", b.archive("alpha"), "--target", b.alpha, "--force"]
        self.sha = b.call(*self.args, script=self.restore)["restore_plan_sha"]
        source = b.home / "tool"
        gov.write(source / "SKILL.md", "new")
        self.cfg = b.home / "governance"
        gov.write(self.cfg / "config.json", dict(skillSources=[dict(type="local", path=str(source), id="local")]))
        self.sync = ["skills", "sync", "--bot", "alpha", "--allow-two-step-swap",
                     "--config", self.cfg / "config.json", "--state-dir", b.home / "gov-state"]

    def governance(self, rc=0):
        return self.b.call(*self.sync, script=gov.SCRIPTS / "gov.py", rc=rc)

    def restore_failure(self):
        return self.b.call(*self.args, "--apply", "--expect-plan-sha", self.sha,
                           script=self.restore, rc=1)

    def test_order_and_contention(self):
        b = self.b
        for module in (gov.fs, backup.fs, backup.probe):
            with module.KernelFileLock("run", b.root), module.KernelFileLock("bot", b.alpha):
                with module.KernelFileLock("root", b.root):
                    with self.assertRaises(module.LockOrderError):
                        module.KernelFileLock("bot", b.alpha).acquire()
                with self.assertRaises(module.LockOrderError):
                    module.KernelFileLock("run", b.root).acquire()
        plan = b.call("backup", *self.state)
        command = ["backup", *self.state, "--apply", "--expect-plan-sha", plan["plan_sha256"]]
        with gov.fs.KernelFileLock("bot", b.alpha):
            self.governance(rc=1)
            self.restore_failure()
            failure = b.call(*command, rc=10)
            self.assertTrue(any(a.get("slug") == "alpha" for a in failure["alerts"]))
            self.assertNotIn("alpha", failure["collected"])
        with gov.fs.KernelFileLock("root", b.root):
            self.restore_failure()
            b.call(*command, rc=1)
        self.assertIn("plan_file", self.governance())

    def test_nonblocking_run(self):
        b = self.b
        schedule = b.apply("schedule", "--provider", "fixture", "--workspace", "here",
                           "--enable-after-verify")
        pre = ["precheck", "--expected-mode", "global", "--binding-id", schedule["binding_id"],
               "--expect-scope-sha", schedule["scope_sha"]]
        sha = b.call("backup")["plan_sha256"]
        # Pause a real backup after the ledger opens and before collection.
        driver = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import bot_backup
from _obb import engine
collect = engine.collect_host

def paused(*args):
    Path("running").touch()
    if sys.stdin.readline().strip() != "continue":
        raise RuntimeError("Missing release")
    return collect(*args)

engine.collect_host = paused
sys.exit(bot_backup.main(["backup", "--apply", "--expect-plan-sha", sys.argv[2]]))
"""
        with subprocess.Popen([*PYTHON, "-c", driver, backup.SCRIPTS, sha], cwd=b.home,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as writer:
            try:
                deadline = time.monotonic() + 20
                while not (b.home / "running").exists():
                    self.assertIsNone(writer.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                active = b.last.read_bytes()
                self.assertIsNone(json.loads(active)["last_run"]["finished_at"])
                b.call(*pre, rc=1)
                self.assertEqual(b.last.read_bytes(), active)
            finally:
                output = writer.communicate(b"continue\n", timeout=30)
            self.assertEqual(writer.returncode, 0, output)
        before = b.last.read_bytes()
        with gov.fs.KernelFileLock("run", b.root):
            for command in (pre, ["backup", "--apply", "--expect-plan-sha", sha]):
                started = time.monotonic()
                b.call(*command, rc=1)
                self.assertLess(time.monotonic() - started, 10)
                self.assertEqual(b.last.read_bytes(), before)

    def test_interrupted_swap(self):
        b = self.b
        plan = self.governance()
        driver = """
import os
import sys
sys.path.insert(0, sys.argv[1])
import gov
import _target_ops as fs
fs.exchange = lambda left, right: False
move = fs.move

def interrupt(source, target):
    move(source, target)
    os._exit(73)

fs.move = interrupt
gov.main(["skills", "sync", "--apply", "--plan-file", sys.argv[2], *sys.argv[3:]])
"""
        proc = subprocess.run([*PYTHON, "-c", driver, gov.SCRIPTS, plan["plan_file"], *self.sync[-4:]],
                              cwd=b.home, timeout=30)
        self.assertEqual(proc.returncode, 73)
        pending = backup.fs.KernelFileLock("bot", b.alpha).path.with_suffix(".pending.json")
        record = backup.read(pending)
        self.assertEqual(record["tx_id"], plan["targets"][0]["tx_id"])
        with self.assertRaises(backup.probe.BotPendingIntentError) as caught:
            backup.probe.freeze("alpha", "alpha", [], True)
        sha = b.call("backup", *self.state)["plan_sha256"]
        failed = b.call("backup", *self.state, "--apply", "--expect-plan-sha", sha, rc=10)
        for message in (str(caught.exception), self.governance(rc=1)["error"],
                        self.restore_failure()["error"], failed["alerts"][0]["recovery"]):
            for part in ("BOT_PENDING_INTENT_PRESENT", record["manifest_path"], "rename", str(pending)):
                self.assertIn(part, message)
        self.assertFalse(self.live.exists())
        Path(record["old_path"]).rename(self.live)
        self.assertEqual((self.live / "SKILL.md").read_bytes(), b"old")
        pending.unlink()
        self.assertEqual(backup.read(Path(record["manifest_path"]))["decision"], "prepared")
        self.assertIn("Unsettled", self.governance(rc=1)["error"])
        script = gov.SCRIPTS / "gov.py"
        location = self.sync[-4:]
        undo = b.call("rollback", "--tx-id", record["tx_id"], *location, script=script)
        result = b.call("rollback", "--apply", "--plan-file", undo["plan_file"], *location, script=script)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(backup.read(Path(record["manifest_path"]))["decision"], "rolled_back")
        scan = b.call("setup", "scan", "--local-only", *location, script=script)
        self.assertEqual(scan["config_state"], "ready")
        self.assertIn("plan_file", self.governance())
        b.apply("backup", *self.state)
        fresh = b.call(*self.args, script=self.restore)
        restored = b.call(*self.args, "--apply", "--expect-plan-sha", fresh["restore_plan_sha"],
                          script=self.restore)
        self.assertTrue(restored["applied"])


class DistributionTests(Sandbox):
    def test_installed_backup_and_isolated_restore(self):
        case = self.fixture(backup.BackupTests)
        case.configure()
        for package, entry, _ in ENTRIES:
            installed = case.alpha / "skills" / package.name
            shutil.copytree(package, installed, ignore=shutil.ignore_patterns("tests", "__pycache__"))
            self.assertFalse((installed / "tests").exists())
            settings = backup.read(next((installed / "assets").rglob("config.example.json")))
            if package == gov.PACKAGE:
                source = settings["templateSources"][0]
                self.assertEqual(source["repo"], "AresJef/orca-bot-templates")
                source["ref"] = hashlib.sha1(b"public revision").hexdigest()
            backup.write(case.alpha / "config" / package.name / "config.json", settings)
            subprocess.run([*PYTHON, installed / "scripts" / entry, "--help"],
                           cwd=case.home, check=True, capture_output=True, timeout=30)
        plan = case.call("backup", "--dry-run")
        result = case.call("backup", "--apply", "--expect-plan-sha", plan["plan_sha256"])
        for response in (plan, result):
            self.assertEqual(response["alerts"], [])
            self.assertEqual(response["collected"], ["alpha", "beta"])
        expected = {p.relative_to(case.alpha): p.read_bytes() for p in case.alpha.rglob("*")
                    if p.is_file() and p.relative_to(case.alpha).parts[0] in backup.probe.ROOTS}
        script = case.home / "isolated/restore_bot.py"
        script.parent.mkdir()
        shutil.copyfile(case.root / "tools" / script.name, script)
        subprocess.run([*PYTHON, script, "--help"], check=True, capture_output=True, cwd=script.parent)
        for index, source in enumerate((case.root / "latest/alpha", case.archive("alpha"))):
            target = case.home / f"restored-{index}"
            command = ["--source", source, "--target", target]
            plan = case.call(*command, "--dry-run", script=script)
            self.assertFalse(target.exists())
            result = case.call(*command, "--apply", "--expect-plan-sha", plan["restore_plan_sha"], script=script)
            self.assertTrue(result["applied"])
            actual = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
            self.assertEqual(set(actual), set(expected))
            for name, content in expected.items():
                self.assertEqual(actual[name], content, name)
            self.assertEqual(list(script.parent.iterdir()), [script])

    def test_sensitive_files_only_block_their_bot(self):
        case = self.fixture(backup.BackupTests)
        case.configure()
        case.apply("backup")
        before = backup.read(case.table)["bots"]["alpha"]
        folder = case.alpha / "config"
        folder.mkdir()
        for name, data in backup.sensitive_files().items():
            with self.subTest(name=name):
                path = folder / name
                path.write_bytes(data)
                (case.bots / "beta/SOUL.md").write_bytes(name.encode())
                plan = case.call("backup", "--dry-run", rc=10)
                result = case.call("backup", "--apply", "--expect-plan-sha", plan["plan_sha256"], rc=10)
                for response in (plan, result):
                    self.assertEqual(response["alerts"], [dict(code="SECRET_DETECTED", slug="alpha")])
                    self.assertEqual(response["collected"], ["beta"])
                self.assertEqual(backup.read(case.table)["bots"]["alpha"], before)
                self.assertEqual((case.root / "latest/beta/SOUL.md").read_bytes(), name.encode())
                self.assertFalse((case.root / "latest/alpha/config" / name).exists())
                for item in (case.root / "latest").rglob("*"):
                    if item.is_file():
                        self.assertNotIn(data, item.read_bytes())
                for archive in (case.root / "snapshots").glob("*.tar.gz"):
                    _, files = backup.fs.read_archive(archive)
                    self.assertNotIn("config/" + name, files)
                    for content in files.values():
                        self.assertNotIn(data, content)
                path.unlink()
