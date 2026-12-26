"""Digest-bound public operations with a process-local offline Orca adapter."""
from dataclasses import replace
import io
import sqlite3
import threading
import time
from types import SimpleNamespace
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

PACKAGE = Path(__file__).resolve().parents[1]
SCRIPT = PACKAGE / "scripts/fleet_ops.py"
MOCKS = PACKAGE.parents[1] / "tests"
sys.path[:0] = [str(SCRIPT.parent), str(MOCKS)]
try:
    import mock_orca
    import fleet_ops
    from _shared import _orca_remote as remote, _rt06 as rt, _fleet_fs as fs
    from _fleet_ops import patrol_setup as ops, state_tx as tx, skills_ops
finally:
    del sys.path[:2]


def read(path):
    return json.loads(path.read_bytes())


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json.dumps(data).encode())


def install(db):
    state = mock_orca.scenario()
    state["hosts"] = state["hosts"][:1]
    state["targets"] = dict(projectId="project", executionTargetId="target")
    state["targets"]["executionTargetType"] = "setup"
    data = db.parent / "data"
    write(data / "orca-profile-index.json", dict(activeProfileId="current"))
    database = data / "profiles/current/profile-state.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database)
    try:
        connection.execute("CREATE TABLE profile_state_documents(domain TEXT, payload TEXT)")
        connection.execute("INSERT INTO profile_state_documents VALUES ('settings', '{}')")
        connection.commit()
    finally:
        connection.close()
    return mock_orca.install(db, state)


class FleetTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.home = home = Path(sandbox.name).resolve()
        self.db = home / "mock.json"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ORCA_", "XDG_"))}
        env.update(HOME=str(home), USERPROFILE=str(home), TMPDIR=str(home),
                   TEMP=str(home), TMP=str(home), APPDATA=str(home / "cfg"),
                   LOCALAPPDATA=str(home / "state"), XDG_CONFIG_HOME=str(home / "cfg"),
                   XDG_STATE_HOME=str(home / "state"), ORCA_USER_DATA_PATH=str(home / "data"))
        env.update(install(self.db))
        if os.name == "posix":
            env["PATH"] = os.pathsep.join(("/usr/bin", "/bin"))
        environment = patch.dict(os.environ, env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.cfg = home / "cfg" / PACKAGE.name
        self.state = home / "state" / PACKAGE.name
        self.active = self.cfg / "config.json"
        self.overlay = self.cfg / "overrides.json"
        self.draft = home / "answers.json"
        self.entity = home / ".agents/skills/demo"
        self.setup = ["setup-apply", "--answers-file", self.draft]
        self.schedule = ["schedule-apply", "--provider", "fixture", "--workspace", "here"]
        self.base = ops.catalog("config.example")
        self.base["modules"].update(skills=False, ai_cli=False, orca_settings=False, safety_baseline=False)
        self.base["baselineValues"] = {"codex": {"custom": 1}}

    def call(self, *args, data=None, rc=0, script=SCRIPT):
        proc = subprocess.run([sys.executable, "-I", "-B", script, *args], cwd=self.home,
                              input=json.dumps(data) if data is not None else "",
                              text=True, capture_output=True, timeout=45)
        self.assertEqual(proc.returncode, rc, (args, proc.stdout, proc.stderr))
        if not proc.stdout:
            self.assertIn("not allowed with argument", proc.stderr)
            return {}
        return json.loads(proc.stdout)

    def apply(self, *args, data=None, rc=0, script=SCRIPT):
        plan = self.call(*args, "--dry-run", data=data, script=script)
        self.assertEqual(plan["status"], "dry_run_ready")
        self.assertRegex(plan["plan_digest"], "^[a-f0-9]{64}$")
        return self.call(*args, "--apply", "--expect-plan-digest", plan["plan_digest"],
                         data=data, rc=rc, script=script)

    def configure(self, **modules):
        self.base["modules"].update(modules)
        write(self.draft, self.base)
        return self.apply(*self.setup)

    def change(self, **fields):
        return self.apply("setup-apply", "--patch-stdin", data=fields)

    def record(self, result):
        identifier = result.get("external_tx_id") or result["tx_id"]
        return self.state / "transactions" / (identifier + ".json")

    def local(self, expected, *args):
        row = self.call("setup-scan", "--local-only", *args)
        self.assertEqual(set(row), set("package install_mode config_path config_state blocked_reason "
                                       "os_platform host_timezone orca_available current_worktree "
                                       "existing_workspaces installed_providers".split()))
        self.assertEqual(row["installed_providers"], ["fixture"])
        self.assertEqual(row["config_state"], expected)
        self.assertEqual(bool(row["blocked_reason"]), expected == "blocked")

    def test_scan_and_cross_state_pending_rollback(self):
        self.local("absent")
        survey = dict(hosts=[dict(kind="local", id="local", platform="linux")])
        result = self.call("setup-scan", "--survey-stdin", data=survey)
        self.assertEqual(result["survey_projection"]["hosts"], survey["hosts"])
        for bad in (dict(bots=[]), dict(hosts=[dict(survey["hosts"][0], specialty="private")])):
            self.call("setup-scan", "--survey-stdin", data=bad, rc=1)
        self.call("setup-scan", "--local-only", "--survey-stdin", rc=2)
        self.configure()
        self.local("ready")
        result = self.change(modules=dict(skills=True))
        path = self.record(result)
        record = read(path)
        self.assertEqual(record["decision"], "committed")
        alternate = ["--state-dir", self.home / "other"]
        write(path, dict(record, decision="pending"))
        self.local("blocked", *alternate)
        before = (self.cfg / "config.prev.json").read_bytes()
        self.call(*self.setup, *alternate, rc=2)
        self.assertEqual((self.cfg / "config.prev.json").read_bytes(), before)
        undo = self.apply("rollback", "--tx-id", result["tx_id"])
        self.assertEqual(undo["status"], "verified_committed")
        self.assertEqual(undo["action_result"], "rolled_back")
        self.assertEqual(read(path)["decision"], "aborted")
        self.local("ready", *alternate)
        write(path, dict(record, post={"0": "damaged"}))
        self.local("blocked")
        write(path, record)
        self.active.write_bytes(b"{")
        self.local("blocked")

    def test_patch_preserves_shadow_and_types(self):
        self.configure()
        write(self.overlay, dict(modules=dict(skills=False), hosts=dict(selected=["peer"])))
        original = self.overlay.read_bytes()
        fields = dict(modules=dict(skills=True), baselineValues=dict(codex=dict(custom=True)))
        plan = self.call("setup-apply", "--patch-stdin", data=fields)
        self.assertIn("baselineValues", plan["changed_fields"])
        self.assertEqual(plan["overrides_shadowed_keys"], ["modules.skills"])
        self.assertFalse(plan["scope_boundary_changed"])
        result = self.change(**fields)
        self.assertIs(result["modules"]["skills"], False)
        self.assertIs(result["draft_modules"]["skills"], True)
        self.assertEqual(result["hosts"]["selected"], ["peer"])
        self.assertEqual(result["draft_hosts"]["selected"], ["local"])
        self.assertIs(read(self.active)["baselineValues"]["codex"]["custom"], True)
        self.assertEqual(self.overlay.read_bytes(), original)
        write(self.draft, dict(self.base, skills=[dict(name="demo", source="zip")]))
        self.call(*self.setup, rc=2)

    def test_patrol_reporting_and_missing_plugin(self):
        self.configure()
        original = self.active.read_bytes()
        self.assertEqual(self.call("patrol")["status"], "CLEAN")
        self.call("patrol", "--precheck", rc=42)
        self.assertEqual(self.active.read_bytes(), original)
        self.change(modules=dict(skills=True))
        report = self.call("patrol")
        self.assertEqual(report["status"], "findings")
        self.assertTrue(report["new_unregistered"])
        self.call("patrol", "--mark-reported", "--run-id", "stale", rc=1)
        self.call("patrol", "--mark-reported", "--run-id", report["run_id"])
        self.assertEqual(self.call("patrol", "--precheck", rc=42)["status"], "CLEAN")
        self.assertEqual(read(self.state / "patrol-meta.json")["seen_unregistered"],
                         report["new_unregistered"])
        self.change(plugins=[dict(name="missing", update=True)])
        report = self.call("patrol", "--precheck")
        self.assertIn(["local", "missing", "missing registered plugin"], report["findings"])
        self.change(hosts=dict(selected=["local", "away"]))
        self.assertIn("away", self.call("patrol", "--precheck", rc=1)["gaps"])

    def automation_calls(self):
        return [c["args"] for c in read(self.db)["calls"] if c["args"][0] == "automations"]

    def test_resume_rename_and_binding(self):
        self.configure()
        disabled = self.apply(*self.schedule)
        self.assertEqual(disabled["schedule"]["status"], "disabled_verified")
        enabled = self.apply(*self.schedule, "--enable-after-verify", "--name", "renamed")
        self.assertEqual(enabled["schedule"]["id"], disabled["schedule"]["id"])
        self.assertEqual(enabled["schedule"]["status"], "enabled_verified")
        self.assertEqual(self.apply(*self.schedule, "--name", "again")["status"], "no_change")
        self.assertEqual(len(read(self.db)["automations"]), 1)
        args = ["patrol", "--precheck", "--binding-id", enabled["binding_id"],
                "--expect-scope-sha", enabled["scope_sha"], "--expected-mode", "global"]
        self.call(*args, rc=42)
        for index, value in [(3, "0" * 64), (5, "0" * 64), (7, "bot")]:
            wrong = args.copy()
            wrong[index] = value
            self.call(*wrong, rc=1)

    def global_create(self, selector):
        self.configure()
        result = self.apply("schedule-apply", "--provider", "fixture", "--" + selector,
                            selector, "--enable-after-verify")
        self.assertEqual(result["schedule"]["status"], "enabled_verified")
        calls = self.automation_calls()[-4:]
        self.assertEqual([args[1] for args in calls], ["create", "show", "edit", "show"])
        self.assertIn("--disabled", calls[0])
        self.assertIn("--" + selector, calls[0])
        self.assertIn("--enabled", calls[2])

    def test_rebind_after_retiring_old_state(self):
        self.configure()
        old = self.apply(*self.schedule)
        previous = old["schedule"]["id"]
        state = read(self.db)
        self.assertFalse(state["automations"][previous]["enabled"])
        relocated = self.home / "new-state"
        command = [*self.schedule, "--state-dir", relocated, "--enable-after-verify"]
        plan = self.call(*command, "--dry-run")
        self.assertEqual(plan["retired_bindings"], [old["binding_id"]])
        result = self.call(*command, "--apply", "--expect-plan-digest", plan["plan_digest"])
        self.assertNotEqual(result["binding_id"], old["binding_id"])
        self.assertNotEqual(result["scope_sha"], old["scope_sha"])
        rows = read(self.db)["automations"]
        self.assertEqual(rows[previous], state["automations"][previous])
        self.assertTrue(rows[result["schedule"]["id"]]["enabled"])

    def test_global_project(self):
        self.global_create("project")

    def test_global_repo(self):
        self.global_create("repo")

    def test_bot_schedule(self):
        bot = self.home / ".orca/bots/bot"
        write(bot / "bot.json", dict(id="bot", name="fixture-bot"))
        installed = bot / "skills" / PACKAGE.name
        shutil.copytree(PACKAGE, installed)
        script = installed / "scripts/fleet_ops.py"
        write(self.draft, self.base)
        self.apply(*self.setup, script=script)
        self.apply("schedule-apply", "--bot", "fixture-bot", "--enable-after-verify", script=script)
        row, = read(self.db)["automations"].values()
        self.assertEqual(row["bot"]["botId"], "bot")
        self.assertIs(row["enabled"], True)

    def schedule_fault(self, fault, rc):
        self.configure()
        write(self.db, dict(read(self.db), fault_after_enable=fault))
        result = self.apply(*self.schedule, "--enable-after-verify", rc=rc)
        edits = [args for args in self.automation_calls() if args[1] == "edit"]
        self.assertIn("--enabled", edits[0])
        if fault == "lost":
            self.assertEqual(result["status"], "disabled_reverted")
            self.assertIn("--disabled", edits[1])
            self.assertEqual(self.automation_calls()[-1][1], "show")
        else:
            self.assertEqual(result["schedule"]["status"], "outcome_unknown")
            self.assertEqual(len(edits), 1)
            self.assertEqual(read(self.record(result))["decision"], "pending")

    def test_lost_show(self):
        self.schedule_fault("lost", 1)

    def test_owner_drift(self):
        self.schedule_fault("third", 3)

    def assert_clean_skills(self):
        self.assertEqual(list(self.entity.parent.glob(".ofo-*")), [])

    def test_migration_requires_two_independent_approvals(self):
        self.configure(skills=True)
        source = self.home / ".codex/skills/demo"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_bytes(b"X")
        self.call("skills-migrate", "--stage", "2", rc=2)
        first = ["skills-migrate", "--stage", "1"]
        second = ["skills-migrate", "--stage", "2"]
        plan = self.call(*first)
        self.assertFalse(self.entity.exists())
        self.call(*first, "--apply", "--expect-plan-digest", plan["plan_digest"])
        self.assertTrue(skills_ops.link_matches(source, self.entity))
        migration = read(self.active)["migration"]
        self.assertEqual(migration["stage"], 1)
        self.assertEqual(read(self.active)["skills"], [])
        preview = self.call(*second)
        self.assertNotEqual(preview["plan_digest"], plan["plan_digest"])
        self.call(*second, "--apply", "--expect-plan-digest", plan["plan_digest"], rc=2)
        self.assertEqual(read(self.active)["migration"], migration)
        self.apply(*second)
        self.assertEqual(read(self.active)["migration"], dict(migration, stage=2))
        self.assertEqual(read(self.active)["skills"][0]["source"], "local_only")
        self.assert_clean_skills()

    def test_plugin_permission_partial_and_unknown(self):
        self.base["plugins"] = [dict(name=key, update=True) for key in ("a", "b")]
        self.configure(skills=True)
        result = self.apply("skills-apply", rc=2)
        self.assertTrue(result["changed_any"])
        self.assertEqual([item["status"] for item in result["plugins"]], ["updated", "permission_required"])
        record = read(self.record(result))
        self.assertTrue(record["partial"])
        self.assertEqual(record["decision"], "aborted")
        write(self.db, dict(read(self.db), plugin_exit=1))
        result = self.apply("skills-apply", rc=3)
        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(result["plugins"][-1]["status"], "unknown")
        self.assertEqual(read(self.record(result))["decision"], "pending")

    def external(self, value, extra="", rc=3):
        self.entity.mkdir(parents=True)
        (self.entity / "SKILL.md").write_bytes(b"X")
        expected = tx.digest({"SKILL.md": hashlib.sha256(b"Y").hexdigest()})
        self.base["skills"] = [dict(name="demo", source="external_command", expected_tree_sha256=expected)]
        self.configure(skills=True)
        self.call("skills-apply", rc=2)
        code = f"from pathlib import Path\nPath('demo/SKILL.md').write_bytes({value!r})\n" + extra
        command = dict(enabled=True, affected_skills=["demo"], argv=[sys.executable, "-I", "-B", "-c", code])
        write(self.overlay, dict(external_command=command))
        result = self.apply("skills-apply", rc=rc)
        self.assert_clean_skills()
        self.assertEqual((self.entity / "SKILL.md").read_bytes(), value)
        if rc == 3:
            self.assertEqual(result["status"], "recovery_required")
            records = [read(path) for path in (self.state / "transactions").glob("*.json")]
            pending, = [item for item in records if item["decision"] == "pending"]
            self.assertFalse(pending["post"])
            backup = self.state / "backups" / pending["tx_id"] / "0/SKILL.md"
            self.assertEqual(backup.read_bytes(), b"X")
        return result

    def test_external_success_and_rollback(self):
        result = self.external(b"Y", rc=0)
        self.apply("rollback", "--tx-id", result["tx_id"])
        self.assertEqual((self.entity / "SKILL.md").read_bytes(), b"X")
        self.assert_clean_skills()

    def test_external_third_value(self):
        self.external(b"Z")

    def test_external_undeclared_sibling(self):
        self.external(b"Y", "Path('sibling').write_bytes(b'Z')")
        self.assertEqual((self.entity.parent / "sibling").read_bytes(), b"Z")

    def test_native_update_cli_contract(self):
        self.entity.mkdir(parents=True)
        (self.entity / "SKILL.md").write_bytes(b"X")
        self.base["skills"] = [dict(name="demo", source="orca_bundled")]
        self.configure(skills=True)
        result = self.apply("skills-apply")
        self.assertEqual(result["status"], "verified_committed")
        self.assertEqual((self.entity / "SKILL.md").read_bytes(), b"Y")
        calls = [item["args"] for item in read(self.db)["calls"] if item["args"][:2] == ["skills", "update"]]
        self.assertEqual([args for args in calls if "--dry-run" not in args],
                         [["skills", "update", "--skill", "demo", "--json"]])
        self.assertIn("--dry-run", calls[-1])
        for args in (["skills", "update", "--skill", "demo", "--apply"],
                     ["skills", "update", "--all", "--expect-plan-digest", "fake"],
                     ["bot", "tools", "fixture-bot"], ["automations", "runs", "job"]):
            proc = subprocess.run([os.environ["ORCA_CLI_COMMAND"], *args, "--json"],
                                  capture_output=True, timeout=10)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(b"Unknown command", proc.stderr)

    def test_venv_git_drift(self):
        self.venv_conflict("git")

    def test_venv_mode_drift(self):
        self.venv_conflict("mode")

    def test_nested_venv_drift(self):
        self.venv_conflict("nested")

    def venv_conflict(self, case):
        archive = self.home / "demo.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("SKILL.md", b"Y")
            bundle.writestr("scripts/tool.py", b"pass\n")
        self.base["skills"] = [dict(name="demo", source="zip", archive=str(archive),
                                    sha256=hashlib.sha256(archive.read_bytes()).hexdigest())]
        self.configure(skills=True)
        (self.entity / ".venv").mkdir(parents=True)
        (self.entity / "SKILL.md").write_bytes(b"X")
        original = tx.image(self.entity)
        # The verification subprocess observes the approved post-image before
        # changing an unrelated part of the tree and reporting a failed check.
        probe = self.home / "verify.py"
        probe.write_text("""import json
from pathlib import Path
import sys

home = Path(__file__).parent
ledger = next(p for p in (home / "state/orca-fleet-ops/transactions").glob("*.json")
              if json.loads(p.read_bytes())["decision"] == "pending")
(home / "approved.json").write_bytes(ledger.read_bytes())
case = sys.argv[1]
if case == "mode":
    path = Path("scripts/tool.py")
    path.chmod(0o400)
else:
    path = Path(".git/info/exclude" if case == "git" else "scripts/.venv/Z")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"Z")
(home / "changed").touch()
raise SystemExit(1)
""", encoding="utf-8")
        spec = dict(rebuild=["{python}", "-I", "-B", "-m", "venv", "--without-pip", "{venv}"],
                    verify=["{venv_python}", "-I", "-B", str(probe), case])
        write(self.overlay, dict(localVenv={"demo": spec}))
        result = self.apply("skills-apply", rc=3)
        self.assertTrue((self.home / "changed").exists())
        self.assertEqual(result["status"], "recovery_required")
        approved = read(self.home / "approved.json")
        ledger = self.record(approved)
        record = read(ledger)
        self.assertEqual(record["decision"], "pending")
        self.assertEqual(record["post"], approved["post"])
        self.assertNotEqual(record["post"]["0"], tx.image(self.entity))
        self.assertEqual(tx.image(self.state / "backups" / ledger.stem / "0"), original)
        if case == "mode":
            path = self.entity / "scripts/tool.py"
            self.addCleanup(path.chmod, 0o600)
            self.assertFalse(path.stat().st_mode & 0o200)
        else:
            path = self.entity / (".git/info/exclude" if case == "git" else "scripts/.venv/Z")
            self.assertEqual(path.read_bytes(), b"Z")

    def test_virtual_environment_failure_and_retention(self):
        self.configure(skills=True)
        env = self.entity / ".venv"
        env.mkdir(parents=True)
        (env / "old").write_bytes(b"original")
        (self.entity / "SKILL.md").write_bytes(b"X")
        spec = dict(rebuild=["{python}", "-I", "-B", "-m", "venv", "--without-pip", "{venv}"],
                    verify=["{python}", "-I", "-B", "-c", "raise SystemExit(1)"])
        records = []
        for index in range(3):
            archive = self.home / f"demo-{index}.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("SKILL.md", f"release {index}")
            entry = dict(name="demo", source="zip", archive=str(archive),
                         sha256=hashlib.sha256(archive.read_bytes()).hexdigest())
            self.change(skills=[entry])
            if index == 0:
                self.call("skills-apply", rc=2)
                write(self.overlay, dict(localVenv={"demo": spec}))
                result = self.apply("skills-apply", rc=1)
                self.assertEqual(result["status"], "rolled_back")
                self.assertEqual(read(self.record(result))["decision"], "aborted")
                self.assertEqual((env / "old").read_bytes(), b"original")
                self.assertEqual((self.entity / "SKILL.md").read_bytes(), b"X")
                self.assert_clean_skills()
                spec["verify"] = ["{venv_python}", "-I", "-B", "--version"]
                write(self.overlay, dict(localVenv={"demo": spec}))
            result = self.apply("skills-apply")
            records.append(self.record(result))
            self.assertTrue((env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")).is_file())
            self.assert_clean_skills()
        self.rotate()
        self.assertEqual([read(path).get("expired", False) for path in records], [True, False, False])
        for record in records[1:]:
            self.assertTrue((self.state / "backups" / record.stem / "0/.venv").is_dir())

    def rotate(self):
        for index in range(6):
            self.change(modules=dict(ai_cli=index % 2 == 0))

    def test_conflict_retains_original_and_external_bytes_across_rotation(self):
        self.configure(safety_baseline=True)
        target = self.home / ".codex/config.toml"
        target.parent.mkdir()
        original = b'approval_policy = "never"  # keep\r\n'
        target.write_bytes(original)
        if os.name == "posix":
            target.chmod(0o600)
        result = self.apply("baseline-apply")
        self.assertIn(b'approval_policy = "on-request"  # keep\r\n', target.read_bytes())
        target.write_bytes(b"custom = 33\n")
        conflict = self.call("rollback", "--tx-id", result["tx_id"], rc=3)
        self.assertEqual(conflict["status"], "recovery_required")
        self.rotate()
        self.assertFalse(read(self.record(result)).get("expired", False))
        self.assertEqual((self.state / "backups" / result["tx_id"] / "0").read_bytes(), original)
        self.assertEqual(target.read_bytes(), b"custom = 33\n")

    def test_virtual_zip_checks_actual_target_identity(self):
        scope = ["peer", "other"]
        self.base["hosts"]["selected"] = scope
        self.configure(safety_baseline=True)
        archive = self.home / "pkg.zip"
        archive.write_bytes(ops.package_bytes())
        self.assertEqual(self.call("setup-scan", "--local-only", script=archive)["config_state"], "ready")
        request = dict(op="preview", command="baseline-apply", scope=scope, registry=tx.digest([[], []]))

        def batch(**fields):
            return self.call("batch", script=archive, data=dict(request, **fields))

        self.assertEqual(batch()["code"], 2)
        self.assertEqual(batch(target_host="peer")["code"], 2)
        state = read(self.db)
        request["host_anchor"] = dict(machineName="fixture", platform="darwin")
        preview = batch(target_host="peer")["result"]
        self.assertEqual(preview["target_host"], "peer")
        state["hosts"][0]["machineName"] = "other"
        write(self.db, state)
        for target in scope:
            result = batch(target_host=target, op="commit", approval=preview["plan_digest"])
            self.assertEqual(result["code"], 2)

    def test_bundled_version_skew(self):
        self.entity.mkdir(parents=True)
        (self.entity / "SKILL.md").write_bytes(b"X")
        self.configure(skills=True)
        config = dict(self.base, skills=[dict(name="demo", source="orca_bundled")],
                      hosts=dict(selected=["local", "remote"], exclude=[]))
        write(self.active, config)
        anchor = dict(machineName="peer", platform="linux")
        peer = dict(code=0, target_host="remote", result=dict(target_host="remote", host_anchor=anchor,
                    bundled_digests={"demo": "b" * 64}, changes=[]))
        hosts = [read(self.db)["hosts"][0], dict(id="remote", kind="environment", **anchor)]
        with patch.object(ops.remote, "discover_hosts", return_value=hosts), \
                patch.object(ops, "dispatch", return_value=peer):
            rc, result = self.main("skills-apply", "--dry-run")
            self.assertEqual((rc, result["error"]), (2, "ORCA_APP_VERSION_SKEW"))
        self.assertEqual((self.entity / "SKILL.md").read_bytes(), b"X")

    def test_json_baseline_only_edits_scalars_and_blocks_duplicate_keys(self):
        self.base["safetyBaseline"] = ["claude"]
        self.configure(safety_baseline=True)
        path = self.home / ".claude/settings.json"
        path.parent.mkdir()
        raw = (b'{"x":[1,{"nested":true}], "autoMemoryEnabled" : true, "env": {'
               b'"DISABLE_AUTOUPDATER":"1","CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC":"1",'
               b'"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS":"1"}}\n')
        path.write_bytes(raw)
        if os.name == "posix":
            path.chmod(0o600)
        result = self.apply("baseline-apply")
        self.assertEqual(path.read_bytes(), raw.replace(b" : true", b" : false"))
        self.apply("rollback", "--tx-id", result["tx_id"])
        self.assertEqual(path.read_bytes(), raw)
        corrupt = b'{"x":true,"x":false}'
        path.write_bytes(corrupt)
        self.call("baseline-apply", rc=2)
        self.assertEqual(path.read_bytes(), corrupt)

    def main(self, *args):
        # Run the CLI exception mapping with the same mocked modules as the test.
        with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]), \
                patch.object(sys, "argv", [str(SCRIPT), *args]):
            import fleet_ops
            return fleet_ops.main()

    def test_external_writer_after_batch_before_commit(self):
        self.entity.mkdir(parents=True)
        target = self.entity / "SKILL.md"
        target.write_bytes(b"X")
        expected = tx.digest({"SKILL.md": hashlib.sha256(b"Y").hexdigest()})
        self.base["skills"] = [dict(name="demo", source="external_command", expected_tree_sha256=expected)]
        self.configure(skills=True)
        code = "from pathlib import Path\nPath('demo/SKILL.md').write_bytes(b'Y')"
        command = dict(enabled=True, affected_skills=["demo"], argv=[sys.executable, "-I", "-B", "-c", code])
        write(self.overlay, dict(external_command=command))
        preview = self.call("skills-apply")
        local_plan = ops.local_plan

        def build(*args):
            plan = local_plan(*args)
            verify = plan.verify

            def concurrent_write():
                verify()
                target.write_bytes(b"Z")

            plan.verify = concurrent_write
            return plan

        with patch.object(ops, "local_plan", build):
            rc, result = self.main("skills-apply", "--apply", "--expect-plan-digest",
                                   preview["plan_digest"])
        self.assertIn("Post-image changed", result["error"])
        self.assertEqual((rc, result["status"]), (3, "recovery_required"))
        self.assertEqual(target.read_bytes(), b"Z")
        self.assert_clean_skills()


ANCHOR = dict(machineName="peer-host", platform="darwin")
LOCAL = dict(id="local", kind="local", **ANCHOR)
PEER = dict(id="peer", kind="environment", **ANCHOR)
WORK = dict(
    id="work",
    path="/work/folder",
    branch="main",
    identity=dict(key="alias"),
    hostId="local",
    projectId=None,
    repoId="folder",
    projectHostSetupId=None,
)
REPO = dict(id="work2", identity=dict(key="repo"), path="/work/repo", branch="main",
            hostId="local", projectId="project", repoId="repo", projectHostSetupId="setup")
SOURCES = [
    dict(id=kind, name="demo", providers=["agent-skills"], sourceKind=kind, sourceLabel=kind, description="")
    for kind in ("home", "plugin")
]
PATROL = SimpleNamespace(
    precheck=True, mark_reported=False, binding_id=None, expect_scope_sha=None, expected_mode=None
)


def routed(args, **kwargs):
    if args == ["agent", "installed"]:
        return dict(agents=[dict(id="fixture", name="fixture", default=True)])
    if args == ["worktree", "list"]:
        return dict(worktrees=[WORK, REPO, dict(REPO, id="work3")], truncated=False)
    raise RuntimeError("Forbidden route")


class FleetContractTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        home = self.home = Path(sandbox.name).resolve()
        env = dict(
            {key: value for key, value in os.environ.items() if not key.startswith(("ORCA_", "XDG_"))},
            USERPROFILE=str(home),
            LOCALAPPDATA=str(home / "state"),
            APPDATA=str(home / "cfg"),
            XDG_STATE_HOME=str(home / "state"),
            XDG_CONFIG_HOME=str(home / "cfg"),
            HOME=str(home),
            ORCA_USER_DATA_PATH=str(home / "data"),
            ORCA_CLI_COMMAND=str(home / "no-real-cli"),
            TMPDIR=str(home),
        )
        changes = patch.dict(os.environ, env, clear=True)
        changes.start()
        self.addCleanup(changes.stop)
        self.ctx = tx.context(SimpleNamespace(config_dir=None, state_dir=None), SCRIPT)
        self.config = ops.catalog("config.example")
        self.config["modules"] = {k: False for k in self.config["modules"]}
        self.md = home / ".agents/skills/demo/SKILL.md"
        self.md.parent.mkdir(parents=True)
        self.md.write_bytes(b"X")
        self.args = SimpleNamespace(
            provider="fixture",
            workspace="alias",
            bot=None,
            bot_id=None,
            repo=None,
            project=None,
            host=None,
            project_id=None,
            execution_target_id=None,
            name="patrol",
            timezone="UTC",
            rrule="FREQ=DAILY",
            enable_after_verify=False,
        )

    def cli(self, *args, data=None):
        with (
            patch.object(sys, "argv", ["fleet_ops.py", *args, "--json"]),
            patch.object(sys, "stdin", io.StringIO(json.dumps(data))),
        ):
            return fleet_ops.main()

    def native(self, kind="update", digest="1" * 64):
        return dict(
            executed=False,
            scope="global",
            planDigest=digest,
            notInstalled=[],
            plan=dict(
                skills=[
                    dict(
                        name="demo",
                        digest=fs.sha256_bytes(b"Y"),
                        ops=[
                            dict(path=str(self.md.parent), role="shared", kind=kind, cleanup=[]),
                            dict(path=str(self.home / ".claude/skills/demo"), role="agent", kind="keep"),
                        ],
                    )
                ]
            ),
        )

    def test_M05_native_and_sources(self):
        self.config["modules"]["skills"] = True
        self.config.update(skills=[dict(name="demo", source="orca_bundled")], plugins=[dict(name="abc")])
        tx.save(self.ctx.config_location, self.config)
        calls = []

        def invoke(argv, **options):
            self.assertNotIn("ORCA_ENVIRONMENT", options["env"])
            dry = "--dry-run" in argv
            names = ["--all"] if "--all" in argv else ["--skill", "demo"]
            self.assertEqual(
                argv, ["fixture", "skills", "update", *names, *(["--dry-run"] if dry else []), "--json"]
            )
            calls.append(dry)
            result = self.native("keep" if self.md.read_bytes() == b"Y" else "update")
            if not dry:
                self.assertEqual(calls[-2:], [True, False])
                result["executed"] = True
                self.md.write_bytes(b"Y")
            return SimpleNamespace(returncode=0, stdout=json.dumps(result).encode())

        with (
            patch.object(remote, "resolve_orca_bin", return_value="fixture"),
            patch.object(subprocess, "run", side_effect=invoke),
            patch.object(skills_ops, "installed", return_value=SOURCES),
            patch.object(skills_ops, "plugins", return_value=[dict(pluginKey="abc", version="1")]),
            patch.object(remote, "discover_hosts", return_value=[LOCAL]),
        ):
            facts = ops.collect(self.config)
            self.assertEqual(set(facts["sources"]["demo"]), {"home", "plugin"})
            self.assertEqual(facts["plugins"], {"abc": "1"})
            self.assertEqual(facts["bundled_pending"]["demo"], ["update"])
            rc, preview = self.cli("skills-apply")
            self.assertEqual(rc, 0, preview)
            rc, result = self.cli("skills-apply", "--apply", "--expect-plan-digest", preview["plan_digest"])
            self.assertEqual(rc, 0, result)
            self.assertEqual(calls.count(False), 1)
            self.assertEqual(calls[-3:], [True, False, True])
            self.assertEqual(self.md.read_bytes(), b"Y")
            self.assertEqual(self.cli("skills-apply")[1]["changes"], [])
        for field, value in (("path", "/unapproved"), ("kind", "skip"), ("cleanup", ["other"])):
            bad = self.native()["plan"]["skills"][0]
            bad["ops"][0][field] = value
            with self.assertRaises(ValueError):
                skills_ops.shared_targets({"demo": bad})
        with (
            patch.object(remote, "resolve_orca_bin", return_value="fixture"),
            patch.object(subprocess, "run") as run,
        ):
            for code, obj in [(1, self.native()), (0, dict(ok=True, result=self.native()))]:
                run.return_value = SimpleNamespace(returncode=code, stdout=json.dumps(obj).encode())
                with self.assertRaises((RuntimeError, ValueError)):
                    skills_ops.native_update(["demo"])

    def test_M05_drift_skew_and_identity(self):
        registration = dict(name="demo", source="orca_bundled")
        plan = tx.Plan(self.ctx, "skills-apply")
        plan.details["expected_trees"] = {}
        item = self.native()["plan"]["skills"][0]
        with patch.object(
            skills_ops, "native_update", side_effect=[("1" * 64, {"demo": item}), ("2" * 64, {"demo": item})]
        ) as native:
            skills_ops.plan_bundled(plan, ["demo"], {"demo": registration})
            with self.assertRaisesRegex(ValueError, "drift"):
                plan.batch[0]()
            self.assertEqual(native.call_count, 2)
        self.config["hosts"]["selected"] = ["peer", "other"]
        self.config["modules"]["skills"] = True
        self.config["skills"] = [registration]

        def dispatch(host, *args, **kwargs):
            key = host["id"]
            return dict(
                code=0,
                target_host=key,
                result=dict(
                    target_host=key,
                    host_anchor=ANCHOR,
                    changes=[],
                    bundled_digests={"demo": ("a" if key == "peer" else "b") * 64},
                ),
            )

        with (
            patch.object(remote, "discover_hosts", return_value=[PEER, dict(PEER, id="other")]),
            patch.object(ops, "dispatch", side_effect=dispatch),
        ):
            with self.assertRaisesRegex(ValueError, "ORCA_APP_VERSION_SKEW"):
                ops.fleet_plan(self.ctx, "skills-apply", self.config)
        with patch.object(remote, "discover_hosts", return_value=[LOCAL]):
            request = dict(scope=["peer"], target_host="peer", host_anchor=ANCHOR)
            self.assertEqual(ops.verified_host(request), "peer")
            for anchor in (
                None,
                dict(ANCHOR, machineName=""),
                dict(ANCHOR, machineName="other"),
                dict(ANCHOR, platform="linux"),
            ):
                with self.assertRaises(ValueError):
                    ops.verified_host(dict(request, host_anchor=anchor))
        with patch.object(remote, "discover_hosts", return_value=[dict(LOCAL, machineName=" ")]):
            with self.assertRaises(ValueError):
                ops.verified_host(dict(request, host_anchor=dict(ANCHOR, machineName=" ")))
        self.config["hosts"]["selected"] = ["peer"]
        with (
            patch.object(remote, "discover_hosts", return_value=[dict(PEER, machineName=None)]),
            patch.object(remote, "run_orca_cli_minimal", return_value=ANCHOR) as name,
        ):
            hosts, _, gaps = ops.routes(self.config, deadline=time.monotonic() + 2)
            self.assertFalse(gaps)
            self.assertEqual(ops.host_anchor(hosts["peer"]), ANCHOR)
            self.assertEqual(name.call_args.args[0], ["host", "name", "--environment", "peer", "--json"])

    def test_M06_profile(self):
        root = self.home / "data"
        self.assertIn("local-default", ops.db_path().parts)
        index = root / "orca-profile-index.json"
        tx.save(index, dict(activeProfileId="one"))
        db_path = ops.db_path()
        self.assertEqual(db_path, root / "profiles/one/profile-state.db")
        db_path.parent.mkdir(parents=True)
        db = sqlite3.connect(db_path)
        db.execute("CREATE TABLE profile_state_documents(domain TEXT, payload TEXT)")
        db.execute(
            "INSERT INTO profile_state_documents VALUES ('settings', ?)",
            (json.dumps({"outer": {"inner": False}, "null": None}),),
        )
        db.commit()
        db.close()
        before = db_path.read_bytes()
        self.assertEqual(
            ops.settings(["outer.inner", "missing", "null"]),
            {"outer.inner": False, "missing": {"status": "unset"}, "null": None},
        )
        self.assertEqual(db_path.read_bytes(), before)
        read = tx.read

        def switch(*args, **kwargs):
            result = read(*args, **kwargs)
            tx.save(index, dict(activeProfileId="two"))
            return result

        with patch.object(tx, "read", side_effect=switch), self.assertRaisesRegex(ValueError, "changed"):
            ops.settings([])
        with self.assertRaises(FileNotFoundError):
            ops.settings([])
        tx.save(index, dict(activeProfileId="../escape"))
        with self.assertRaises(ValueError):
            ops.db_path()
        index.write_text('{"activeProfileId":"x","activeProfileId":"y"}')
        with self.assertRaises(ValueError):
            ops.db_path()

    def test_M07_patch(self):
        self.config["aiCliStates"] = {}
        tx.save(self.ctx.config_location, self.config)
        for draft in (
            {"baselineValues": {"codex": {"features.apps": True}}},
            {"aiCliStates": {"codex": "paused"}},
        ):
            rc, plan = self.cli("setup-apply", "--patch-stdin", data=draft)
            self.assertEqual(rc, 0, plan)
            rc, result = self.cli(
                "setup-apply",
                "--patch-stdin",
                "--apply",
                "--expect-plan-digest",
                plan["plan_digest"],
                data=draft,
            )
            self.assertEqual(rc, 0, result)
            key = next(iter(draft))
            self.assertEqual(tx.read(self.ctx.config_location)[key], draft[key])
        for bad in (
            {"unknown": 1},
            {"external_command": {}},
            {"localVenv": {}},
            {"modules": {"ai_cli": 1}},
            {"aiCliStates": {"bad": "active"}},
            {"hosts": {"bad": []}},
            {"baselineValues": {"codex": {"k": []}}},
            {"baselineValues": {"codex": {"bad..key": True}}},
            {"plugins": [{"name": "a", "unknown": 0}]},
            {"examples": {"unknown": False}},
            {"skills": [{"source": "local_only", "name": "a", "unknown": False}]},
        ):
            self.assertEqual(self.cli("setup-apply", "--patch-stdin", data=bad)[0], 2, bad)

    def zip_case(self, when):
        archive = self.home / "test.zip"
        with zipfile.ZipFile(archive, "w") as out:
            out.writestr("SKILL.md", b"Y")
        self.config.update(
            skills=[dict(name="demo", source="zip", archive=str(archive), sha256=fs.sha256_file(archive))]
        )
        self.config["modules"]["skills"] = True
        tx.save(self.ctx.config_location, self.config)
        original = skills_ops.apply_skills

        def build(plan, config):
            original(plan, config)
            install = plan.actions[0]

            def edit():
                value = install()
                self.assertEqual(self.md.read_bytes(), b"Y")
                self.md.write_bytes(b"Z")
                return value

            def verify():
                if when == "verify":
                    self.md.write_bytes(b"Z")
                raise ValueError("simulated postcheck failure")

            if when == "rename":
                plan.actions[0] = edit
            plan.verify = verify

        with (
            patch.object(remote, "discover_hosts", return_value=[LOCAL]),
            patch.object(skills_ops, "apply_skills", side_effect=build),
        ):
            rc, plan = self.cli("skills-apply")
            self.assertEqual(rc, 0, plan)
            rc, result = self.cli("skills-apply", "--apply", "--expect-plan-digest", plan["plan_digest"])
        path = next((self.ctx.state_dir / "transactions").glob("*.json"))
        record = tx.load_record(self.ctx, path)
        if when == "rollback":
            self.assertEqual(rc, 1, result)
            self.assertEqual(record["decision"], "aborted")
            self.assertEqual(self.md.read_bytes(), b"X")
        else:
            self.assertEqual(rc, 3, result)
            self.assertEqual(self.md.read_bytes(), b"Z")
            self.assertEqual(record["decision"], "pending")
            self.assertNotEqual(record["post"].get("0"), tx.image(self.md.parent))
            backup = tx.backup_path(self.ctx, path.stem, 0, None)
            self.assertEqual((backup / "SKILL.md").read_bytes(), b"X")

    def test_M10_rename(self):
        self.zip_case("rename")

    def test_M10_verify(self):
        self.zip_case("verify")

    def test_M10_rollback(self):
        self.zip_case("rollback")

    def test_M11_disabled_modules_before_routing(self):
        for ids in (["peer"], ["local"], ["peer", "local"]):
            self.config["hosts"]["selected"] = ids
            with patch.object(ops, "routes") as routes, patch.object(ops, "dispatch") as send:
                for command in ("skills-apply", "baseline-apply"):
                    with self.assertRaisesRegex(ValueError, "disabled"):
                        ops.fleet_plan(self.ctx, command, self.config)
                routes.assert_not_called()
                send.assert_not_called()

    def test_M15_timeout_and_normal_cleanup(self):
        self.config["hosts"]["selected"] = ["peer"]
        tx.save(self.ctx.config_location, self.config)
        cleanup_calls = []
        event = threading.Event()

        def close(tracker, *, deadline):
            self.assertIs(threading.current_thread(), threading.main_thread())
            self.assertGreater(deadline, time.monotonic())
            cleanup_calls.append(tracker)
            event.set()
            return dict(
                verified_clean=False,
                creating=1,
                remaining=[("peer", "terminal")],
                errors=[dict(host_id="peer")],
                create_unverified=[dict(host_id="peer")],
                interpreter_unverified=[("peer", "terminal")],
            )

        def send(*args, **kwargs):
            self.assertIn("deadline", kwargs)
            self.assertEqual(json.loads(kwargs["stdin"])["host_anchor"], ANCHOR)
            if slow:
                event.wait(1)
            return b'{"target_host":"peer"}'

        with (
            patch.object(remote, "discover_hosts", return_value=[PEER]),
            patch.object(ops, "WORK_BUDGET", 0.08),
            patch.object(remote, "run_memory_zip_dispatch", side_effect=send) as dispatch,
            patch.object(remote.RemoteSessionTracker, "close_all", close),
        ):
            for slow in (True, False):
                rc, report = ops.patrol(self.ctx, PATROL, self.config)
                self.assertEqual(rc, 1, report)
                reason = report["gaps"]["peer"]
                self.assertEqual("timeout" in reason, slow)
                for key in ("creating", "remaining", "errors", "create_unverified", "interpreter_unverified"):
                    self.assertIn(key, reason)
                self.assertIs(cleanup_calls[-1], dispatch.call_args.kwargs["tracker"])
            self.config["modules"]["safety_baseline"] = True
            with self.assertRaisesRegex(ValueError, "cleanup unverified"):
                ops.fleet_plan(self.ctx, "baseline-apply", self.config)
            self.assertEqual(len(cleanup_calls), 3)
        self.config["modules"]["safety_baseline"] = False
        with (
            patch.object(remote, "discover_hosts", return_value=[PEER]),
            patch.object(remote, "run_memory_zip_dispatch", side_effect=send),
        ):
            self.assertEqual(ops.patrol(self.ctx, PATROL, self.config)[0], 42)

    def test_M15_preview_and_commit_tracking(self):
        self.config["hosts"]["selected"] = ["peer"]
        self.config["modules"]["safety_baseline"] = True
        trackers = []
        closed = []

        def close(tracker, *, deadline):
            self.assertIs(threading.current_thread(), threading.main_thread())
            closed.append(tracker)
            return dict(verified_clean=True)

        def send(*args, **kwargs):
            request = json.loads(kwargs["stdin"])
            trackers.append(kwargs["tracker"])
            self.assertGreater(kwargs["deadline"], time.monotonic())
            result = dict(target_host="peer", host_anchor=ANCHOR, changes=[], plan_digest="e" * 64)
            if request["op"] == "commit":
                self.assertEqual(request["approval"], "e" * 64)
                result.update(status="verified_committed", changed_any=True)
            return json.dumps(dict(target_host="peer", code=0, result=result)).encode()

        with (
            patch.object(remote, "discover_hosts", return_value=[PEER]),
            patch.object(remote, "run_memory_zip_dispatch", side_effect=send),
            patch.object(remote.RemoteSessionTracker, "close_all", close),
        ):
            plan = ops.fleet_plan(self.ctx, "baseline-apply", self.config)
            self.assertEqual(plan.after()[0], 0)
        self.assertEqual(closed, trackers)
        self.assertEqual(len(set(closed)), 2)

    @patch.object(remote, "discover_hosts", return_value=[LOCAL])
    @patch.object(remote, "run_orca_routed", side_effect=routed)
    def test_P202_migration(self, *mocks):
        old = self.ctx
        python, script, sha = ops.boundary(old)
        ownership = dict(workspaceMode="existing", workspaceId="work", agentId="fixture")
        binding = tx.digest([sha, ownership, "local"])
        flags = ["--config-dir", str(old.config_dir), "--state-dir", str(old.state_dir)]
        command = rt.build_rt06_wrapper(
            python_exe=python,
            script_path=script,
            subcmd=ops.SPEC.subcmd,
            binding_id=binding,
            scope_sha=sha,
            expected_mode="global",
            outer_hard_limit=60,
            extra_flags=flags,
        )
        row = dict(ownership, id="retired", enabled=False, name="patrol", precheck=dict(command=command))
        entry = dict(automation=row, decoded=rt.decode_rt06_wrapper(command))
        tx.save(
            old.state_dir / "bindings" / (binding + ".json"), dict(id=row["id"], scope_sha=sha, mode="global")
        )

        def schedule(ctx, inventory, pending=None):
            plan = tx.Plan(ctx, "schedule-apply")
            with patch.object(rt, "inspect_schedules", return_value=inventory):
                ops.schedule(ctx, self.args, plan, self.config, pending or [])
            return plan

        new = replace(old, state_dir=self.home / "new-state")
        config = self.home / "new-config"
        for ctx in (new, replace(old, config_dir=config, config_location=config / "config.json")):
            self.assertEqual(schedule(ctx, [entry]).details["retired_bindings"], [binding])
        with patch.object(sys, "executable", str(self.home / "other-python")):
            self.assertEqual(schedule(old, [entry]).details["retired_bindings"], [binding])
        for inventory in (
            [entry, entry],
            [dict(entry, automation=dict(row, enabled=True))],
            [dict(entry, decoded=None)],
            [dict(entry, automation=dict(row, id="other"))],
        ):
            with self.assertRaises(ValueError):
                schedule(new, inventory)
        with self.assertRaises(ValueError):
            schedule(old, [entry])
        with self.assertRaises(ValueError):
            schedule(new, [entry], [dict(intent=dict(binding_id=binding))])

    def test_P205_cache(self):
        barrier = threading.Barrier(3)
        urls = ["https://example.invalid/" + str(i) for i in range(3)]

        def network(url, **kwargs):
            barrier.wait(2)
            return dict(status=200, etag=url, data=b'{"ok":true}')

        jobs = {url: lambda url=url: tx.fetch_json(self.ctx, url, set()) for url in urls}
        with patch.object(tx.common, "http_fetch_url", side_effect=network):
            results, gaps = ops.run_jobs(jobs, time.monotonic() + 4)
        self.assertFalse(gaps)
        self.assertEqual(len(results), 3)
        cache = tx.read(self.ctx.state_dir / "http-cache.json")
        self.assertEqual({k: v["etag"] for k, v in cache.items()}, {k: k for k in urls})
        with patch.object(tx.common, "http_fetch_url", return_value=dict(status=304)) as network:
            self.assertEqual(tx.fetch_json(self.ctx, urls[0], set()), {"ok": True})
            self.assertEqual(network.call_args.kwargs["etag"], urls[0])
