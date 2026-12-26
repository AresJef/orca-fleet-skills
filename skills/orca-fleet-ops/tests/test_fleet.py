"""Digest-bound public operations with a process-local offline Orca adapter."""
import hashlib
import json
import os
from pathlib import Path
import shlex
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
    state["worktrees"][1].update(state["targets"], repoId="repo")
    env = mock_orca.install(db, state)
    adapter = db.parent / "adapter.py"
    adapter.write_text(f"""import sys
sys.path.insert(0, {str(MOCKS)!r})
import mock_orca
dispatch = mock_orca.dispatch


def handle(state, args, fault):
    if args[:2] == ["agent", "list"]:
        return dict(agents=[dict(id="fixture")])
    if args[:2] == ["skills", "installed"]:
        return dict(skills=[dict(name="demo", sourceKind="home", sourceId="local")])
    if args[:2] == ["plugin", "list"]:
        return dict(plugins=[dict(key=k, version="1") for k in ("a", "b")])
    if args[:2] == ["plugin", "update"]:
        if args[2] == "b":
            raise SystemExit(state.get("plugin_exit", 3))
        return dict(updated=True)
    if args[:2] == ["automations", "show"] and state.get("fault_after_enable"):
        row = state["automations"][args[2]]
        if row["enabled"]:
            if state["fault_after_enable"] == "lost":
                raise SystemExit(1)
            row["agentId"] = "third"
    return dispatch(state, args, fault)


mock_orca.dispatch = handle
sys.exit(mock_orca.main())
""", encoding="utf-8")
    command = [sys.executable, "-I", "-B", str(adapter)]
    if os.name == "nt":
        body = "@" + subprocess.list2cmdline(command) + " %*\n"
    else:
        body = '#!/bin/sh\nexec ' + shlex.join(command) + ' "$@"\n'
    Path(env["ORCA_CLI_COMMAND"]).write_bytes(body.encode())
    return env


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
        state["hosts"][0]["hostId"] = "peer"
        write(self.db, state)
        preview = batch(target_host="peer")["result"]
        self.assertEqual(preview["target_host"], "peer")
        state["hosts"][0]["hostId"] = "other"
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
        native = dict(planDigest="0" * 64, appVersion="1", skills=[
            dict(name="demo", path=str(self.entity), expected_tree_sha256="a" * 64)])
        peer = dict(code=0, result=dict(app_version="2", changes=[
            dict(path=str(self.entity), expected=dict(expected_tree_sha256="b" * 64))]))
        hosts = [dict(id="local", kind="local", platform="darwin"),
                 dict(id="remote", kind="environment", platform="linux")]
        with patch.object(ops.remote, "discover_hosts", return_value=hosts), \
                patch.object(ops.remote, "run_orca_cli_minimal", return_value=native), \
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
