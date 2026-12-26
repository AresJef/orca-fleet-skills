"""Manual governance regression tests with isolated local and remote homes."""
import base64
from contextlib import nullcontext
import io
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import errno
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zlib

PACKAGE = Path(__file__).resolve().parents[1]
SCRIPTS = PACKAGE / "scripts"
PYTHON = [sys.executable, "-I", "-B", "-S", "-O"]
sys.path.insert(0, str(SCRIPTS))
try:
    import gov
    import _target_ops as fs
    import _replace_self as helper
    from _obg import _sources as sources
finally:
    sys.path.pop(0)


def environment(home):
    return dict(HOME=str(home), USERPROFILE=str(home), TMPDIR=str(home), TMP=str(home),
                TEMP=str(home), APPDATA=str(home / "cfg"), LOCALAPPDATA=str(home / "state"),
                XDG_CONFIG_HOME=str(home / "cfg"), XDG_STATE_HOME=str(home / "state"),
                ORCA_CLI_COMMAND=str(home / "missing"), GIT_CONFIG_NOSYSTEM="1",
                GIT_CONFIG_GLOBAL=os.devnull)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = value if isinstance(value, str) else json.dumps(value)
    path.write_bytes(text.encode())


def document(version, overlay="private"):
    return (f"<!-- OVERLAY:START template=base -->\n{overlay}\n<!-- OVERLAY:END -->\n"
            f"<!-- BASE:START -->\n{version}\n<!-- BASE:END -->\n"
            f"<!-- NOTES:START profile=custom -->\n{version}\n<!-- NOTES:END -->\n")


def approve(command, plan):
    return gov.main([*command.split(), "--apply", "--plan-file", plan["plan_file"]])


class Remote:
    def __init__(self, home):
        self.home = home
        self.before = self.lost = False
        self.writes = 0
        self.queries = []

    def call(self, data):
        message = json.loads(zlib.decompress(base64.b64decode(json.loads(data)["compressed"])))
        writing = message["op"] == "apply"
        if writing and self.before:
            raise TimeoutError("before dispatch")
        response = subprocess.check_output(
            [*PYTHON, SCRIPTS / "_target_ops.py"], input=data, timeout=30,
            env=dict(os.environ, **environment(self.home)))
        if writing:
            self.writes += 1
            if self.lost:
                raise TimeoutError("lost reply")
        return response

    def tx_status(self, tx):
        self.queries.append(tx)
        if self.lost:
            raise TimeoutError("lost status")
        return json.loads(self.call(sources.pack(dict(op="tx_status", tx_id=tx))))


class GovernanceTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.home = home = Path(sandbox.name).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ORCA_", "GIT_", "XDG_"))}
        env.update(environment(home))
        self.start(patch.dict(os.environ, env, clear=True))
        self.conf = home / "cfg" / PACKAGE.name / "config.json"
        self.state = home / "state" / PACKAGE.name
        self.bot = home / ".orca/bots/alpha"
        self.soul = self.bot / "SOUL.md"
        self.live = self.bot / "skills/tool"
        self.source = home / "tool"
        self.templates = home / "templates"
        self.base = self.templates / "base.md"
        write(self.bot / "bot.json", dict(id="alpha"))
        write(self.source / "SKILL.md", "Y")
        write(self.live / "SKILL.md", "X")
        self.sections = ["OVERLAY", "BASE", "NOTES"]
        self.registry(self.sections)
        write(self.base, document("new", "public"))
        self.config = dict(skillSources=[dict(type="local", path=str(self.source), id="local")],
                           templateSources=[dict(type="local", path=str(self.templates), id="src")])

    def start(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def registry(self, sections):
        write(self.templates / "registry.json", dict(schemaVersion=1, templates={
            "base": dict(output="base.md", sections=sections)}))

    def cli(self, command, *extra, data=None, rc=0, script=SCRIPTS / "gov.py"):
        proc = subprocess.run([*PYTHON, script, *command.split(), *extra], cwd=self.home,
                              input=json.dumps(data) if data is not None else "",
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, rc, (command, proc.stdout, proc.stderr))
        return json.loads(proc.stdout) if proc.stdout else {}

    def reject(self, reason, command, *args, **options):
        result = self.cli(command, *args, rc=1, **options)
        self.assertEqual(result["status"], "error")
        self.assertIn(reason, result["error"])

    def apply(self, command, plan, **options):
        return self.cli(command, "--apply", "--plan-file", plan["plan_file"], **options)

    def commit(self, command, args):
        plan = self.cli(command + " " + args)
        return self.apply(command, plan)

    def health(self, expected):
        row = self.cli("setup scan --local-only")
        self.assertEqual(set(row), set("package install_mode config_path config_state blocked_reason "
                                       "os_platform host_timezone orca_available current_worktree "
                                       "existing_workspaces installed_providers".split()))
        self.assertEqual(row["config_state"], expected)
        self.assertEqual(bool(row["blocked_reason"]), expected == "blocked")

    def test_config_plan_and_rescue_with_corrupt_overlay(self):
        self.health("absent")
        survey = dict(hosts=[dict(id="local", kind="local")])
        self.assertEqual(self.cli("setup scan --survey-stdin", data=survey)["survey"], survey)
        self.reject("Unexpected survey field", "setup scan --survey-stdin", data=dict(bots=[]))
        plan = self.cli("config apply --patch-stdin", data=self.config)
        self.assertFalse(self.conf.exists())
        self.assertTrue(Path(plan["plan_file"]).is_file())
        for flags in [("--patch-stdin",), ("--bot", "alpha")]:
            self.reject("Apply requires only --apply --plan-file", "config apply --apply --plan-file",
                        plan["plan_file"], *flags, data={})
            self.assertFalse(self.conf.exists())
        tx = self.apply("config apply", plan)["completed"][0]["tx_id"]
        self.health("ready")
        overlay = self.conf.with_name("overrides.json")
        write(overlay, "{")
        self.health("blocked")
        self.assertEqual(self.commit("rollback", tx)["status"], "verified")
        self.assertFalse(self.conf.exists())
        self.assertEqual(self.commit("cleanup-backups", tx)["status"], "verified")
        self.assertEqual(overlay.read_bytes(), b"{")

    def test_skill_rollback_and_cleanup_with_corrupt_main_config(self):
        write(self.conf, self.config)
        result = self.commit("skills sync", "--bot alpha --allow-two-step-swap")
        tx = result["completed"][0]["tx_id"]
        installed = self.live / "SKILL.md"
        self.assertEqual(installed.read_bytes(), b"Y")
        write(self.conf, "{")
        self.health("blocked")
        self.assertEqual(self.commit("rollback", tx)["status"], "verified")
        self.assertEqual(installed.read_bytes(), b"X")
        self.assertEqual(self.conf.read_bytes(), b"{")
        self.assertEqual(self.commit("cleanup-backups", tx)["status"], "verified")
        self.assertFalse(fs.tx_root(tx).exists())
        self.assertEqual(self.conf.read_bytes(), b"{")

    def test_manual_only(self):
        self.assertFalse(list(PACKAGE.rglob("_rt06.py")))
        for command in ("schedule", "schedule-apply", "precheck"):
            self.cli(command, rc=2)

    def test_soul_tag_adopt_sync_and_overlay_boundary(self):
        write(self.conf, self.config)
        self.cli("soul validate")
        self.commit("soul adopt", "--bot alpha")
        self.assertEqual(self.cli("soul check --bot alpha")["status"], "checked")
        write(self.soul, document("old").replace(" template=base", ""))
        self.commit("soul tag", "--bot alpha --template base")
        self.assertEqual(self.soul.read_bytes(), document("old").encode())
        self.commit("soul sync", "--bot alpha")
        self.assertEqual(self.soul.read_bytes(), document("old").replace("old", "new", 1).encode())
        self.commit("soul sync", "--bot alpha --sections NOTES --include-custom")
        self.assertEqual(self.soul.read_bytes(), document("new").encode())
        self.reject("Invalid selection", "soul sync --bot alpha --sections OVERLAY")
        self.registry(["BASE", "OVERLAY", "NOTES"])
        for path, version in [(self.base, "next"), (self.soul, "old")]:
            parts = document(version).split("<!-- ")
            write(path, "".join("<!-- " + parts[i] for i in (3, 4, 1, 2, 5, 6)))
        before = self.soul.read_bytes()
        self.reject("Managed prefix protected", "soul sync --bot alpha")
        self.assertEqual(self.soul.read_bytes(), before)

    def test_duplicate_template_and_minimum_version(self):
        duplicate = dict(self.config["templateSources"][0], id="second")
        write(self.conf, dict(self.config, templateSources=self.config["templateSources"] + [duplicate]))
        self.reject("DUPLICATE_TEMPLATE_ID: base", "soul validate")
        tool = self.home / ("sampletool.cmd" if os.name == "nt" else "sampletool")
        write(tool, ("@echo" if os.name == "nt" else "#!/bin/sh\necho") + " v2.3.4\n")
        if os.name == "posix":
            tool.chmod(0o755)
        os.environ["PATH"] = str(self.home) + os.pathsep + os.environ["PATH"]
        write(self.conf, dict(self.config, minCliVersions={"sampletool": "2.4.0"}))
        self.reject("CLI version below minimum: sampletool", "soul adopt --bot alpha")
        write(self.conf, dict(self.config, minCliVersions={"sampletool": "2.3.3"}))
        self.commit("soul adopt", "--bot alpha")
        self.assertTrue(self.soul.exists())

    def test_references_in_both_rollback_directions(self):
        write(self.conf, self.config)
        write(self.live / "task.py/child", "directory")
        write(self.live / "a", "old")
        for name in ("task.py", "a", "b"):
            write(self.source / name, "script")
            if os.name == "posix":
                (self.source / name).chmod(0o755)
        for reference in (r"skills\tool\task.py", 'exec_files: ["skills/tool/a", "skills/tool/b"]'):
            write(self.base, document(reference))
            reason = "R04 missing file: task.py" if "task.py" in reference else "R04 missing"
            self.reject(reason, "soul adopt --bot alpha")
        sentinel = self.home / ".agents/skills/tool/SKILL.md"
        write(sentinel, "global")
        result = self.commit("skills sync", "--bot alpha --allow-two-step-swap")["completed"][0]
        self.assertTrue(result["global_untouched"])
        self.commit("soul adopt", "--bot alpha")
        self.reject("R04 missing skill: tool", "skills uninstall --bot alpha --skill tool")
        self.reject("R04 missing", "rollback", result["tx_id"])
        (self.source / "b").unlink()
        self.reject("R04 missing file: b", "skills sync --bot alpha --allow-two-step-swap")
        write(self.base, document("no refs"))
        soul_tx = self.commit("soul sync", "--bot alpha --include-custom")["completed"][0]["tx_id"]
        self.commit("rollback", result["tx_id"])
        self.reject("R04 missing", "rollback", soul_tx)
        self.commit("skills uninstall", "--bot alpha --skill tool")
        self.assertFalse(self.live.exists())
        self.assertEqual(sentinel.read_bytes(), b"global")
        write(self.conf, "{")
        self.health("blocked")
        self.assertEqual(self.commit("cleanup-backups", result["tx_id"])["status"], "verified")

    def test_github_archive_eviction_and_offline_manifest(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            archive.add(self.source, arcname="repo/tool")
        github = dict(type="github", id="fixture", repo="example/repo", ref="a" * 40)
        write(self.conf, dict(skillSources=[github]))
        cache = self.state / "cache"
        with patch.object(sources, "fetch", return_value=dict(data=buffer.getvalue())) as fetch:
            self.assertEqual(gov.main("skills check --bot alpha".split())["status"], "checked")
            first = next((cache / "archives").iterdir())
            os.utime(first, (1, 1))
            for index in range(9):
                source = dict(github, ref=f"{index:040x}")
                reader = sources.Sources(self.state)
                reader.tree(source)
                reader.tree(source)
            self.assertEqual(len(list((cache / "archives").iterdir())), 8)
            self.assertFalse(first.exists())
            self.assertEqual(len(list((cache / "manifests").iterdir())), 10)
            with patch.object(sources, "unpack_archive", side_effect=AssertionError):
                self.assertEqual(gov.main("skills check --bot alpha".split())["status"], "checked")
            self.assertEqual(fetch.call_count, 10)

    def test_git_batch_size_independent_of_tree_size(self):
        for index in range(32):
            write(self.source / f"file-{index}", str(index))
        for args in (["init"], ["add", "."], ["-c", "user.name=Fixture", "-c",
                     "user.email=fixture@example.invalid", "commit", "-m", "fixture"]):
            subprocess.run(["git", "-C", self.source, *args], check=True, capture_output=True)
        with patch.object(subprocess, "run", wraps=subprocess.run) as runner:
            files, _, revision = sources.git_tree(dict(path=str(self.source)))
        self.assertEqual(runner.call_count, 4)
        self.assertEqual(len(files), 33)
        self.assertRegex(revision, "^[a-f0-9]{40}$")
        write(self.conf, dict(skillSources=[dict(type="git", id="git", path=str(self.source))]))
        self.assertEqual(self.cli("skills check --bot alpha")["status"], "checked")

    def test_canary_stops_on_drift_then_expands_in_two_waves(self):
        write(self.conf, self.config)
        beta = self.bot.parent / "beta"
        write(beta / "bot.json", dict(id="beta"))
        for folder in (self.bot, beta):
            write(folder / "SOUL.md", document("old"))
        args = "rollout --bot alpha,beta --skill tool --allow-two-step-swap"
        plan = self.cli(args)
        write(self.soul, "drift")
        self.assertEqual(self.apply("rollout", plan, rc=1)["status"], "stopped")
        self.assertFalse((beta / "skills/tool").exists())
        self.assertEqual((beta / "SOUL.md").read_bytes(), document("old").encode())
        write(self.soul, document("old"))
        wave = self.apply("rollout", self.cli(args))
        self.assertEqual(wave["status"], "canary_verified")
        self.assertFalse((beta / "skills/tool").exists())
        self.assertEqual(self.apply("rollout", wave["remaining"])["status"], "verified")
        self.assertEqual((beta / "skills/tool/SKILL.md").read_bytes(), b"Y")

    def test_exec_files_checks_second_entry(self):
        write(self.live / "a", "first")
        write(self.live / "b", "second")
        ref = b'exec_files: ["skills/tool/a",\n "skills/tool/b"]'
        if os.name == "posix":
            (self.live / "a").chmod(0o755)
            (self.live / "b").chmod(0o600)
        else:
            (self.live / "b").unlink()
        with self.assertRaisesRegex(ValueError, "R04 missing .*: b"):
            fs.check_references(self.bot, ref, {})

    def test_interrupted_swap_and_pending_lock(self):
        write(self.conf, self.config)
        plan = self.cli("skills sync --bot alpha --allow-two-step-swap")
        tx = plan["targets"][0]["tx_id"]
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
gov.main(["skills", "sync", "--apply", "--plan-file", sys.argv[2]])
"""
        proc = subprocess.run([*PYTHON, "-c", driver, SCRIPTS, plan["plan_file"]], timeout=30)
        self.assertEqual(proc.returncode, 73)
        self.health("blocked")
        pending = fs.KernelFileLock("bot", self.bot).path.with_suffix(".pending.json")
        self.assertRegex(pending.name, r"^bot_[0-9a-f]{16}\.pending\.json$")
        self.assertEqual(fs.read_json(pending)["tx_id"], tx)
        with self.assertRaises(fs.BotPendingIntentError):
            fs.acquire_bot_lock(self.bot)
        write(self.live / "SKILL.md", "Z")
        self.cli("rollback", tx, rc=1)
        self.assertEqual((self.live / "SKILL.md").read_bytes(), b"Z")
        shutil.rmtree(self.live)
        self.assertEqual(self.commit("rollback", tx)["status"], "verified")
        self.assertEqual((self.live / "SKILL.md").read_bytes(), b"X")
        self.assertFalse(pending.exists())
        self.health("ready")

    def test_transient_sharing_violation(self):
        busy = OSError("busy")
        busy.winerror = 32
        with patch.object(helper.time, "sleep") as sleep:
            from unittest.mock import Mock
            action = Mock(side_effect=[busy, busy, busy, busy, busy, None])
            helper.retry(action)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1, 2, 4, 8])
            self.assertEqual(action.call_count, 6)

    def self_update(self, fault, optimized):
        live = self.bot / "skills" / PACKAGE.name
        new = self.home / PACKAGE.name
        shutil.copytree(PACKAGE, live)
        trace = self.home / "phases"
        entry = live / "scripts/gov.py"
        hook = f"""    with open({str(trace)!r}, 'a') as log:
        print(sys.argv[-1], sys.flags.optimize, Path(__file__).resolve(), file=log)
"""
        write(entry, entry.read_text(encoding="utf-8").replace("    hashes = manifest", hook + "    hashes = manifest"))
        if optimized:
            runner = live / "scripts/_replace_self.py"
            write(runner, runner.read_text(encoding="utf-8").replace('"-S", script', '"-S", "-O", script'))
        shutil.copytree(live, new)
        write(new / "SKILL.md", "updated")
        if fault == "syntax":
            write(new / "scripts/_obg/_sources.py", "broken(")
        elif fault:
            entry = new / "scripts/gov.py"
            injection = "    if phase == 'post':\n"
            if fault == "third":
                injection += "        (root / 'SKILL.md').write_bytes(b'Z')\n"
            injection += "        raise ValueError('injected failure')\n"
            write(entry, entry.read_text(encoding="utf-8").replace(
                "    hashes = manifest", injection + "    hashes = manifest"))
        write(self.bot / "config" / PACKAGE.name / "config.json",
              dict(skillSources=[dict(type="local", path=str(new), id="new")]))
        original = fs.package_at(live)
        script = live / "scripts/gov.py"
        plan = self.cli("skills sync --target-self", script=script)
        tx = plan["targets"][0]["tx_id"]
        self.apply("skills sync", plan, rc=1 if fault == "third" else 0, script=script)
        manifest = fs.load_manifest(tx)
        self.assertEqual(fs.read_json(fs.ledger_path(manifest)), manifest)
        self.assertFalse((fs.tx_root(tx) / "replace.py").exists())
        pending = fs.KernelFileLock("bot", self.bot).path.with_suffix(".pending.json")
        self.assertEqual(pending.exists(), fault == "third")
        phases = ["pre", "post"]
        if fault == "third":
            phases.append("rollback_check")
            self.assertEqual(manifest["decision"], "prepared")
            self.assertEqual((live / "SKILL.md").read_bytes(), b"Z")
        elif fault:
            phases.extend(["rollback_check", "rollback_verify", "rolled_back"])
            self.assertEqual(manifest["decision"], "rolled_back")
            self.assertEqual(fs.package_at(live), original)
        else:
            phases.append("committed")
            self.assertEqual(manifest["decision"], "committed")
            self.assertEqual(fs.package_at(live), fs.package_at(new))
            self.assertFalse(Path(manifest["new_path"]).parent.exists())
        expected = []
        for phase in phases:
            root = Path(manifest["old_path"]) if phase == "rollback_check" else live
            expected.append(f"{phase} {int(optimized)} {root / 'scripts/gov.py'}")
        self.assertEqual(trace.read_text().splitlines(), expected)

    def test_self_commit(self):
        self.self_update(None, False)

    def test_self_commit_optimized(self):
        self.self_update(None, True)

    def test_self_syntax_rollback(self):
        self.self_update("syntax", False)

    def test_self_post_rollback_optimized(self):
        self.self_update("post", True)

    def test_self_preserves_third_value(self):
        self.self_update("third", False)

    def remote_fixture(self):
        home = self.home / "remote"
        self.remote_bot = home / ".orca/bots/alpha"
        write(self.remote_bot / "bot.json", dict(id="alpha"))
        write(self.remote_bot / "SOUL.md", document("old"))
        write(self.conf, dict(self.config, hosts=["away"]))
        self.pipe = Remote(home)
        self.start(patch.object(gov, "channel", side_effect=lambda *args: nullcontext(self.pipe)))
        self.start(patch.object(gov, "target_list", return_value=[("away", sys.platform, "alpha")]))

    def sync_remote(self):
        result = approve("soul sync", gov.main("soul sync --bot alpha".split()))
        self.assertEqual(result["status"], "verified", result)
        return result["completed"][0]["tx_id"]

    def reconnect_cleanup(self, retired):
        self.remote_fixture()
        tx = self.sync_remote()
        ledger = self.state / "tx" / (tx + ".json")
        backup = self.pipe.home / "state" / PACKAGE.name / "backups" / tx
        prior = fs.read_json(ledger)
        if retired:
            self.remote_bot.rename(self.pipe.home / "retired")
            write(self.remote_bot / "bot.json", dict(id="alpha"))
            write(self.remote_bot / "SOUL.md", "replacement")
        else:
            write(self.base, document("latest"))
            latest = self.sync_remote()
        live = (self.remote_bot / "SOUL.md").read_bytes()
        command = ["cleanup-backups", tx]
        plan = gov.main(command)
        self.assertEqual(plan["targets"][0]["expected"]["offline"], retired)
        count = self.pipe.writes
        self.pipe.before = self.pipe.lost = True
        self.assertEqual(approve("cleanup-backups", plan)["status"], "stopped")
        self.assertTrue(fs.read_json(ledger)["remote_intent"])
        self.assertEqual(self.pipe.writes, count)
        self.assertTrue(backup.exists())
        self.health("blocked")
        self.pipe.before = self.pipe.lost = False
        actual = self.pipe.tx_status(tx)
        drift = dict(actual["manifest"], decision="rolled_back")
        drift.pop("integrity")
        drift["integrity"] = fs.digest(drift)
        with patch.object(self.pipe, "tx_status", return_value=dict(actual, manifest=drift)):
            with self.assertRaises(ValueError):
                gov.main(command)
        self.health("blocked")
        retry = gov.main(command)
        self.assertEqual(fs.read_json(ledger), prior)
        self.assertEqual(self.pipe.writes, count)
        self.health("ready")
        self.assertEqual(approve("cleanup-backups", retry)["status"], "verified")
        self.assertFalse(backup.exists())
        self.assertFalse(ledger.exists())
        self.assertEqual(self.pipe.writes, count + 1)
        self.assertEqual((self.remote_bot / "SOUL.md").read_bytes(), live)
        if not retired:
            self.assertTrue((backup.parent / latest / "manifest.json").exists())
        self.health("ready")

    def test_remote_cleanup_history(self):
        self.reconnect_cleanup(False)

    def test_remote_cleanup_retired(self):
        self.reconnect_cleanup(True)

    def remote_third(self, rollback):
        self.remote_fixture()
        command = ["rollback", self.sync_remote()] if rollback else "soul sync --bot alpha".split()
        plan = gov.main(command)
        tx = plan["targets"][0]["tx_id"]
        self.pipe.lost = True
        self.assertEqual(approve("rollback" if rollback else "soul sync", plan)["status"], "stopped")
        self.assertIn(tx, self.pipe.queries)
        self.pipe.lost = False
        write(self.remote_bot / "SOUL.md", "Z")
        with self.assertRaisesRegex(ValueError, "^Remote third value$"):
            gov.main(["rollback", tx])
        self.health("blocked")
        self.assertEqual((self.remote_bot / "SOUL.md").read_bytes(), b"Z")

    def test_remote_sync_third(self):
        self.remote_third(False)

    def test_remote_rollback_third(self):
        self.remote_third(True)

    def test_github_ref_etag_and_archive_reuse(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            archive.add(self.source, arcname="repo/tool")
        revision = "b" * 40
        source = dict(type="github", repo="example/tool", ref="main")
        replies = [dict(status=200, data=json.dumps({"sha": revision}).encode(), etag="fixture"),
                   dict(data=buffer.getvalue()), dict(status=304)]
        with patch.object(sources, "fetch", side_effect=replies) as fetch:
            first = sources.Sources(self.state).tree(source)
            second = sources.Sources(self.state).tree(source)
            self.assertEqual(first, second)
            self.assertEqual(first[2], revision)
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(fetch.call_args.args[1], "fixture")


def signed(m, **changes):
    result = dict(m, **changes)
    result.pop("integrity", None)
    result["integrity"] = fs.digest(result)
    return result


def interrupt(tx, case):
    m = fs.history(tx)
    prepared = signed(m, decision="prepared")
    fs.atomic_write_json(fs.ledger_path(m), prepared)
    if case != "split":
        fs.atomic_write_json(fs.manifest_path(m), prepared)
    live = Path(m["live_path"])
    if case == "X":
        if m["existed_before"]:
            live.write_bytes(fs.read_bytes(fs.backup_path(m)))
        else:
            live.unlink()
    elif case == "Z":
        live.write_bytes(b"Z")
    elif case == "bad":
        fs.backup_path(m).write_bytes(b"bad")
    elif case == "identity":
        folder = Path(m["bot_dir"])
        retired = folder.with_name(folder.name + "-retired")
        folder.rename(retired)
        shutil.copytree(retired, folder)
        if (retired / "bot.json").exists():
            (retired / "bot.json").unlink()
    elif case == "missing":
        fs.ledger_path(m).unlink()
    elif case == "unrelated":
        fs.atomic_write_json(fs.ledger_path(m), signed(prepared, plan_sha256="d" * 64))
    return m


class BrokenConnection(Remote):
    def call(self, data):
        msg = json.loads(zlib.decompress(base64.b64decode(json.loads(data)["compressed"])))
        if msg["op"] == "apply" and msg["request"]["action"] == "sync":
            super().call(data)
            with patch.dict(os.environ, environment(self.home)):
                self.record = interrupt(msg["request"]["tx_id"], self.case)
            raise TimeoutError("lost after dispatch")
        return super().call(data)


class GovernanceRecoveryTests(unittest.TestCase):
    def fresh(self):
        c = GovernanceTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        return c

    def test_installed_agents(self):
        self.fresh()

        def cli(args, timeout):
            return {
                ("worktree", "list"): dict(worktrees=[]),
                ("agent", "installed"): dict(agents=[dict(id="installed", name="Installed", default=True)]),
            }[tuple(args)]

        with (
            patch.object(gov.remote, "resolve_orca_bin", return_value="offline"),
            patch.object(gov.remote, "run_orca_routed", side_effect=cli),
        ):
            self.assertEqual(
                gov.main(["setup", "scan", "--local-only"])["installed_providers"], ["installed"]
            )

    def test_bot_home_identity(self):
        c = self.fresh()
        root = c.bot.parent
        c.bot.rename(root / "real")
        write(c.bot / "bot.json", {"id": "another"})
        write(root / "broken/bot.json", "{")
        write(root / "empty/bot.json", {})
        write(root / "scalar/bot.json", "null")
        write(root / "file", "noop")
        (root / "unrelated").mkdir()
        write(c.home / "outside/bot.json", dict(id="alpha"))
        (root / "symlink").symlink_to(c.home / "outside", target_is_directory=True)
        (root / "linkfile").mkdir()
        (root / "linkfile/bot.json").symlink_to(c.home / "outside/bot.json")
        self.assertEqual(fs.bot_home("alpha"), root / "real")
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            fs.bot_home("missing")
        write(c.bot / "bot.json", dict(id="alpha"))
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            fs.bot_home("alpha")

    def test_remote_canary_order(self):
        c = self.fresh()
        write(c.conf, dict(c.config, hosts=["away"]))
        for key in ("alpha", "beta"):
            bot = c.home / "peer/.orca/bots" / key
            write(bot / "bot.json", dict(id=key))
            write(bot / "SOUL.md", document("old"))
        pipe = Remote(c.home / "peer")
        c.start(patch.object(gov, "channel", side_effect=lambda *args: nullcontext(pipe)))
        c.start(
            patch.object(
                gov.remote,
                "discover_hosts",
                return_value=[dict(id="away", platform=sys.platform, needs_verification=False)],
            )
        )
        c.start(patch.object(gov.remote, "list_host_bots", return_value=[dict(id="alpha"), dict(id="beta")]))
        args = "rollout --host away --bot".split()
        plan = gov.main(args + ["beta,alpha"])
        self.assertEqual([r["bot_id"] for r in plan["targets"]], ["beta", "beta", "alpha", "alpha"])
        self.assertEqual(approve("rollout", plan)["status"], "canary_verified")
        for bad in ("beta,beta", "beta,missing"):
            with self.assertRaises(ValueError):
                gov.main(args + [bad])

    def test_prepared_file_rescue(self):
        for kind in ("config", "soul", "remote", "absent"):
            for case in ("X", "Y", "split", "Z", "bad", "missing", "unrelated", "identity"):
                if kind == "absent" and case not in ("X", "Y"):
                    continue
                with self.subTest(kind=kind, case=case):
                    c = self.fresh()
                    try:
                        self.file_case(c, kind, case)
                    finally:
                        c.doCleanups()

    def file_case(self, c, kind, case):
        if kind == "remote":
            c.remote_fixture()
            c.pipe = BrokenConnection(c.pipe.home)
            c.pipe.case = case
            plan = gov.main("soul sync --bot alpha".split())
            result = approve("soul sync", plan)
            self.assertEqual(result["status"], "stopped", result)
            m = c.pipe.record
            self.assertEqual(c.pipe.writes, 1)
        else:
            if kind != "absent":
                fs.ensure_private_dir(c.conf.parent)
                write(c.conf, c.config)
            write(c.soul, document("old"))
            if kind == "soul":
                result = c.commit("soul sync", "--bot alpha")
            else:
                plan = c.cli("config apply --patch-stdin", data={"canary": False})
                result = c.apply("config apply", plan)
            m = interrupt(result["completed"][0]["tx_id"], case)
        tx = m["tx_id"]
        live = Path(m["live_path"])
        old = fs.optional_bytes(live)
        inode = live.stat().st_ino if live.exists() else None
        c.health("blocked")
        with self.assertRaises((ValueError, OSError, RuntimeError, subprocess.SubprocessError)):
            gov.main(["config", "apply"])
        with self.assertRaises((ValueError, OSError, RuntimeError, subprocess.SubprocessError)):
            gov.main(["cleanup-backups", tx])
        if case in ("Z", "bad", "missing", "unrelated", "identity"):
            with self.assertRaises((ValueError, OSError, RuntimeError, subprocess.SubprocessError)):
                gov.main(["rollback", tx])
            self.assertEqual(fs.optional_bytes(live), old)
            c.health("blocked")
            if kind == "remote":
                self.assertEqual(c.pipe.writes, 1)
            return
        plan = gov.main(["rollback", tx])
        self.assertEqual(fs.optional_bytes(live), old)
        if kind == "remote":
            self.assertEqual(c.pipe.writes, 1)
        if case == "Y" and kind == "soul":
            live.write_bytes(b"Z")
            self.assertEqual(approve("rollback", plan)["status"], "stopped")
            self.assertEqual(live.read_bytes(), b"Z")
            live.write_bytes(old)
        result = approve("rollback", plan)
        self.assertEqual(result["status"], "verified", result)
        if case == "X" and inode:
            self.assertEqual(live.stat().st_ino, inode)
        if kind == "remote":
            self.assertEqual(c.pipe.writes, 2)
        self.assertEqual(fs.snapshot(live, m["kind"]), m["before"])
        record = fs.read_json(c.state / "tx" / (tx + ".json"))
        self.assertEqual(record["decision"], "rolled_back")
        with patch.dict(os.environ, environment(c.pipe.home) if kind == "remote" else {}):
            self.assertEqual(fs.history(tx), record)
            self.assertEqual(fs.read_json(fs.ledger_path(record)), record)
        c.health("absent" if kind == "absent" else "ready")

    def test_cross_platform_manifests_and_lost_receipts(self):
        c = self.fresh()
        write(c.conf, c.config)
        result = c.commit("skills sync", "--bot alpha --allow-two-step-swap")
        original = fs.history(result["completed"][0]["tx_id"])
        ctx = gov.state.runtime(SCRIPTS / "gov.py", None, str(c.home / "controller"))
        for controller, target in (
            ("darwin", "windows"),
            ("linux", "win32"),
            ("win32", "linux"),
            ("win32", "darwin"),
        ):
            path_type = PureWindowsPath if target in ("windows", "win32") else PurePosixPath
            root = path_type("D:/sandbox" if path_type is PureWindowsPath else "/srv/sandbox")
            fields = ("bot_dir", "state_dir", "live_path", "old_path", "new_path")
            paths = {k: str(root.joinpath(*Path(original[k]).relative_to(c.home).parts)) for k in fields}
            m = signed(original, env_id="peer", platform=target, **paths)
            keys = ("tx_id", "env_id", "platform", "bot_id", "kind")
            base = {k: m[k] for k in keys}
            tx = m["tx_id"]
            request = dict(
                base,
                action="sync",
                skill=m["skill"],
                expected={k: m[k] for k in ("before", "after", "live_path", "changed")},
            )
            ledger = ctx.state_dir / "tx" / (tx + ".json")
            for lost in (False, True):
                peer = unittest.mock.Mock()
                with patch.object(sys, "platform", controller), patch.object(gov, "rpc") as rpc:
                    for action, receipt in (
                        ("sync", m),
                        ("rollback", signed(m, decision="rolled_back")),
                        ("cleanup-backups", dict(tx_id=tx, decision="cleaned")),
                    ):
                        if action == "sync":
                            item = request
                        else:
                            previous = fs.read_json(ledger)
                            item = dict(
                                base,
                                action=action,
                                expected=dict(integrity=previous["integrity"], live=previous["after"]),
                            )
                        checksum = m["plan_sha256"] if action == "sync" else "a" * 64
                        if action == "cleanup-backups":
                            peer.tx_status.return_value = dict(
                                missing=True,
                                tx_id=tx,
                                cleanup=dict(integrity=previous["integrity"], plan_sha256=checksum),
                            )
                        else:
                            peer.tx_status.return_value = dict(
                                manifest=receipt, current=receipt["after" if action == "sync" else "before"]
                            )
                        rpc.side_effect = TimeoutError if lost else None
                        rpc.return_value = receipt
                        self.assertEqual(gov.apply_item(ctx, peer, item, checksum), receipt)
                        if action != "cleanup-backups":
                            self.assertEqual(fs.read_json(ledger), receipt)
                    self.assertEqual(peer.tx_status.call_count, 3 if lost else 0)
                    self.assertFalse(ledger.exists())
            intent = dict(request, plan_sha256=m["plan_sha256"], previous=None)
            for field in fields:
                for bad in (
                    "relative",
                    "../bad",
                    str(root / ".." / "bad"),
                    "C:bad",
                    "\\bad",
                    "/bad" if path_type is PureWindowsPath else "C:\\bad",
                ):
                    with self.assertRaises(ValueError):
                        gov.remote_manifest(signed(m, **{field: bad}), intent)
                incomplete = dict(m)
                del incomplete[field]
                with self.assertRaises((KeyError, ValueError)):
                    gov.remote_manifest(signed(incomplete), intent)
            for key, value in (
                ("platform", "bogus"),
                ("platform", "win32" if target == "windows" else "windows"),
                ("env_id", "elsewhere"),
                ("bot_id", "beta"),
                ("skill", "wrong"),
                ("tx_id", "a" * 32),
            ):
                wrong = signed(m, **{key: value})
                with self.assertRaises(ValueError):
                    gov.remote_manifest(wrong, intent)
                with patch.object(gov, "rpc", return_value=wrong), self.assertRaises(ValueError):
                    gov.apply_item(ctx, peer, request, m["plan_sha256"])
                unresolved = fs.read_json(ledger)
                self.assertTrue(unresolved["remote_intent"])
                peer.tx_status.return_value = dict(manifest=wrong, current=m["after"])
                with self.assertRaises(ValueError):
                    gov.reconcile(peer, ledger, unresolved)
                self.assertEqual(fs.read_json(ledger), unresolved)
                ledger.unlink()

    def test_self_update_exhaustion(self):
        for case in ("auto", "manual", "liveZ", "oldZ", "newZ", "warning"):
            with self.subTest(case=case):
                c = self.fresh()
                try:
                    self.self_case(c, case)
                finally:
                    c.doCleanups()

    def self_case(self, c, case):
        name = PACKAGE.name
        live = c.bot / "skills" / name
        new = c.home / name
        shutil.copytree(PACKAGE, live)
        runner = live / "scripts/_replace_self.py"
        log = c.home / "attempts"
        injection = f"""
    with open({str(log)!r}, "a") as stream:
        print(source.name,file=stream)
    case={case!r}
    if source.name=="new" or (source.name==".old" and case=="manual"):
        if source.name=="new" and len(Path({str(log)!r}).read_text().splitlines())==7:
            if case=="liveZ":
                target.mkdir()
                (target/"SKILL.md").write_bytes(b"Z")
            if case in ("newZ","oldZ"):
                (source.parent/("new" if case=="newZ" else ".old")/"SKILL.md").write_bytes(b"Z")
        exc=OSError("busy")
        exc.winerror=32
        raise exc
"""
        text = (
            runner.read_text()
            .replace("    source.rename(target)", injection + "    source.rename(target)")
            .replace("time.sleep(delay)", "pass")
        )
        if case == "warning":
            text = text.replace("retry(helper.unlink)", 'raise OSError("busy cleanup")')
        write(runner, text)
        shutil.copytree(live, new)
        write(new / "SKILL.md", "Y")
        write(
            c.bot / "config" / name / "config.json",
            dict(skillSources=[dict(type="local", path=str(new), id="new")]),
        )
        script = live / "scripts/gov.py"
        original = fs.package_at(live)
        plan = c.cli("skills sync --target-self", script=script)
        tx = plan["targets"][0]["tx_id"]
        proc = subprocess.run(
            [*PYTHON, script, "skills", "sync", "--apply", "--plan-file", plan["plan_file"]],
            cwd=c.home,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(log.read_text().splitlines().count("new"), 6, proc.stderr)
        pending = fs.KernelFileLock("bot", c.bot).path.with_suffix(".pending.json")
        m = fs.history(tx)
        old = Path(m["old_path"])
        if case in ("auto", "warning"):
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"], "rolled_back")
            if case == "warning":
                self.assertIn("Helper cleanup warning", proc.stderr)
        else:
            self.assertEqual(proc.returncode, 1)
            self.assertTrue(pending.exists())
            self.assertEqual(m["decision"], "prepared")
            c.cli("rollback", tx, rc=1)
            if case != "manual":
                slot = {"oldZ": old, "newZ": Path(m["new_path"]), "liveZ": live}[case]
                self.assertEqual((slot / "SKILL.md").read_bytes(), b"Z")
                if case == "newZ":
                    old.rename(live)
                    c.cli("rollback", tx, script=script, rc=1)
                self.assertTrue(pending.exists())
                return
            self.assertEqual(log.read_text().splitlines().count(".old"), 6)
            self.assertFalse(live.exists())
            old.rename(live)
            self.assertEqual(c.cli("setup scan --local-only", script=script)["config_state"], "blocked")
            plan = c.cli("rollback --tx-id", tx, "--dry-run", script=script)
            self.assertTrue(pending.exists())
            self.assertEqual(c.apply("rollback", plan, script=script)["status"], "verified")
        self.assertFalse(pending.exists())
        self.assertEqual(fs.package_at(live), original)
        final = fs.history(tx)
        self.assertEqual(final["decision"], "rolled_back")
        self.assertEqual(fs.read_json(fs.ledger_path(final)), final)
        self.assertEqual(c.cli("setup scan --local-only", script=script)["config_state"], "ready")


class CleanupRetryTests(unittest.TestCase):
    def fresh(self):
        c = GovernanceTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        fs.ensure_private_dir(c.conf.parent)
        write(c.conf, c.config)
        write(c.soul, document("old"))
        return c

    @unittest.skipUnless(os.name == "posix", "POSIX directory mode enforcement")
    def test_cleanup_permission_retry(self):
        for kind in (
            "soul",
            "controller_config",
            "private_skill",
            "target_self",
            "remote_soul",
            "remote_skill",
        ):
            with self.subTest(kind=kind):
                c = self.fresh()
                try:
                    self.check_retry(c, kind)
                finally:
                    c.doCleanups()

    def check_retry(self, c, kind):
        remote = kind.startswith("remote")
        script = SCRIPTS / "gov.py"
        if remote:
            c.remote_fixture()
            write(c.remote_bot / "skills/tool/SKILL.md", "X")
        if kind == "target_self":
            c.self_update(None, False)
            script = c.bot / "skills" / fs.PACKAGE / "scripts/gov.py"
            tx = next(fs.backup_root().iterdir()).name
        else:
            if kind == "controller_config":
                command = "config apply"
                plan = c.cli("config apply --patch-stdin", data={"canary": False})
            else:
                command = "soul sync" if kind.endswith("soul") else "skills sync"
                plan = gov.main(command.split() + ["--bot", "alpha"])
            result = approve(command, plan)
            self.assertEqual(result["status"], "verified", result)
            tx = result["completed"][0]["tx_id"]

        def preview():
            if kind == "target_self":
                return c.cli("cleanup-backups", tx, script=script)
            return gov.main(["cleanup-backups", tx])

        def apply(plan, rc):
            if kind == "target_self":
                return c.apply("cleanup-backups", plan, rc=rc, script=script)
            return approve("cleanup-backups", plan)

        with patch.dict(os.environ, environment(c.pipe.home)) if remote else nullcontext():
            record = fs.history(tx)
            root = fs.tx_root(tx)
            parent = fs.backup_path(record).parent
            ledger = fs.ledger_path(record)
            receipt = fs.backup_root().parent / "cleanup-receipts" / (tx + ".json")
        live = Path(record["live_path"])
        expected = fs.snapshot(live, record["kind"])

        def inventory():
            return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}

        original = inventory()
        self.assertEqual(fs.read_json(ledger), record)
        first = preview()
        controller = c.state / "tx" / (tx + ".json")
        if remote:
            c.pipe.lost = True
        for directory in (root, parent):
            directory.chmod(0o500)
        try:
            for directory in (root, parent):
                with self.assertRaises(PermissionError) as raised:
                    (directory / "denied").touch(exist_ok=False)
                self.assertEqual(raised.exception.errno, errno.EACCES)
            failure = apply(first, 1)
            self.assertEqual(failure["status"], "stopped", failure)
            if not remote:
                self.assertIn("Errno 13", failure["error"])
            self.assertEqual(inventory(), original)
            self.assertEqual(fs.read_json(ledger), record)
            self.assertFalse(receipt.exists())
            self.assertEqual(fs.snapshot(live, record["kind"]), expected)
            if remote:
                self.assertTrue(fs.read_json(controller)["remote_intent"])
                self.assertEqual(c.pipe.writes, 1)
                c.health("blocked")
        finally:
            for directory in (root, parent):
                directory.chmod(0o700)
        if remote:
            c.pipe.lost = False
        retry = preview()
        self.assertEqual(retry["targets"][0]["tx_id"], tx)
        if remote:
            self.assertEqual(fs.read_json(controller), record)
            self.assertEqual(c.pipe.writes, 1)
            self.assertIn(tx, c.pipe.queries)
        result = apply(retry, 0)
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(result["completed"][0]["decision"], "cleaned")
        self.assertEqual(fs.snapshot(live, record["kind"]), expected)
        self.assertFalse(root.exists())
        self.assertFalse(ledger.exists())
        if remote:
            self.assertFalse(controller.exists())
            self.assertEqual(c.pipe.writes, 2)
            self.assertEqual(
                fs.read_json(receipt), dict(integrity=record["integrity"], plan_sha256=retry["plan_sha256"])
            )
        self.assertEqual(c.cli("setup scan --local-only", script=script)["config_state"], "ready")


@unittest.skipUnless(os.name == "nt", "Windows-only real runtime tests")
class WindowsGovernanceTests(unittest.TestCase):
    def test_exclusive_handle_move_retry(self):
        with patch.object(sys, "path", [str(PACKAGE.parents[1] / "tests"), *sys.path]):
            import mock_orca
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "new"
            target = Path(directory) / "live"
            source.write_bytes(b"Y")
            attempts = []
            errors = []

            def move():
                attempts.append(source)
                if len(attempts) == 1:
                    with mock_orca.exclusive_handle(source):
                        try:
                            helper.move(source, target)
                        except OSError as exc:
                            errors.append(exc.winerror)
                            self.assertIn(exc.winerror, (5, 32, 33))
                            raise
                else:
                    helper.move(source, target)

            with patch.object(helper.time, "sleep", wraps=helper.time.sleep) as backoff:
                helper.retry(move)
            self.assertEqual(errors, [32])
            backoff.assert_called_once_with(0.5)
            self.assertEqual(len(attempts), 2)
            self.assertEqual(target.read_bytes(), b"Y")
            self.assertFalse(source.exists())
