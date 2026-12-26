"""Offline integration faults at the boundary between preview and execution."""
from pathlib import Path
import threading
from unittest.mock import patch


if __package__:
    from .sandbox import Sandbox, backup, fleet, gov
else:
    from sandbox import Sandbox, backup, fleet, gov


SCHEDULE = ["schedule", "--provider", "fixture", "--workspace", "here"]
PATCH = ["setup-apply", "--patch-stdin"]


class ScheduleRecoveryTests(Sandbox):
    def setUp(self):
        self.ops = fleet.FleetTests()
        self.addCleanup(self.ops.doCleanups)
        self.ops.setUp()
        self.ops.configure()
        self.command = [*self.ops.schedule, "--enable-after-verify"]

    def inject(self, **faults):
        fleet.write(self.ops.db, dict(fleet.read(self.ops.db), **faults))

    def lose_create(self):
        self.inject(lose_create=True)
        result = self.ops.apply(*self.command, rc=3)
        self.assertEqual(result["schedule"]["status"], "outcome_unknown")
        row, = fleet.read(self.ops.db)["automations"].values()
        self.assertIs(row["enabled"], False)
        return row["id"]

    def test_h5_resume_lost_create(self):
        identifier = self.lose_create()
        result = self.ops.apply(*self.command)
        self.assertEqual(result["schedule"], dict(id=identifier, status="enabled_verified"))
        self.assertEqual(list(fleet.read(self.ops.db)["automations"]), [identifier])
        actions = [args[1] for args in self.ops.automation_calls()]
        self.assertEqual(actions.count("create"), 1)
        self.assertIn("list", actions[actions.index("create") + 1:])
        self.assertEqual(actions[-3:], ["show", "edit", "show"])

    def test_h5_resume_business_drift(self):
        identifier = self.lose_create()
        self.inject(on_enabled_show=dict(row=dict(prompt="changed business instruction")))
        result = self.ops.apply(*self.command, rc=1)
        self.assertEqual(result["status"], "disabled_reverted")
        calls = self.ops.automation_calls()
        self.assertEqual(calls[-2][1:3], ["edit", identifier])
        self.assertIn("--disabled", calls[-2])
        self.assertEqual(calls[-1][1:3], ["show", identifier])
        row, = fleet.read(self.ops.db)["automations"].values()
        self.assertEqual(row["prompt"], "changed business instruction")
        self.assertIs(row["enabled"], False)

    def test_h5_lost_show(self):
        identifier = self.lose_create()
        self.inject(on_enabled_show=dict(lost=True))
        result = self.ops.apply(*self.command, rc=1)
        self.assertEqual(result["status"], "disabled_reverted")
        calls = self.ops.automation_calls()
        self.assertEqual([row[1] for row in calls[-4:]], ["show", "show", "edit", "show"])
        self.assertTrue(all(row[2] == identifier for row in calls[-4:]))
        self.assertIn("--disabled", calls[-2])
        self.assertIs(fleet.read(self.ops.db)["automations"][identifier]["enabled"], False)

    def test_h5_owner_changed(self):
        identifier = self.lose_create()
        self.inject(on_enabled_show=dict(row=dict(agentId="other")))
        result = self.ops.apply(*self.command, rc=3)
        self.assertEqual(result["schedule"]["status"], "outcome_unknown")
        edits = [row for row in self.ops.automation_calls() if row[1] == "edit"]
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0][2], identifier)
        self.assertIn("--enabled", edits[0])


class RootChangeTests(Sandbox):
    def setUp(self):
        self.b = self.fixture(backup.BackupTests)
        self.b.configure()
        self.config = self.b.ctx.config_location
        self.new = dict(backupRoot=str(self.b.home / "new"))

    def test_h1_partial_stop_and_guarded_restart(self):
        # This is the operator procedure. The package owns schedule creation
        # and root switching, the operator approves each stop and fallback.
        b = self.b
        run = backup.engine.run
        plans = [b.apply(*SCHEDULE, "--enable-after-verify", *extra)
                 for extra in ([], ["--catchup-only"])]
        ids = [plan["receipt"]["id"] for plan in plans]
        originals = backup.read(b.db)["automations"]
        self.assertEqual(set(ids), set(originals))
        self.assertNotEqual(plans[0]["binding_id"], plans[1]["binding_id"])
        original_config = backup.read(self.config)
        boundary = backup.config.boundary(b.ctx, b.root)

        def show(identifier):
            return run(["automations", "show", identifier], environment="local")["automation"]

        states = dict.fromkeys(ids, "untouched")
        for identifier in ids:
            self.assertEqual(show(identifier), originals[identifier])
            self.assertIs(originals[identifier]["enabled"], True)
            if identifier == ids[1]:
                db = backup.read(b.db)
                db["faults"][str(len(db["calls"]) + 1)] = dict(lost=True)
                backup.write(b.db, db)
            try:
                run(["automations", "edit", identifier, "--disabled"], environment="local")
                self.assertIs(show(identifier)["enabled"], False)
                states[identifier] = "stopped"
            except RuntimeError:
                states[identifier] = "unknown"
                break
        self.assertEqual(states, {ids[0]: "stopped", ids[1]: "unknown"})
        calls = backup.read(b.db)["calls"]
        self.assertEqual([c["args"][1] for c in calls[-5:]], ["show", "edit", "show", "show", "edit"])
        for call in calls[-5:]:
            args = call["args"]
            self.assertEqual(args[args.index("--environment") + 1], "local")
        self.assertEqual(backup.read(self.config), original_config)

        def fallback(identifier):
            current = backup.config.views(b.ctx)["effective"]
            if backup.config.boundary(b.ctx, Path(current["backupRoot"])) != boundary:
                return False
            if states[identifier] != "stopped" or show(identifier) != dict(originals[identifier], enabled=False):
                return False
            return backup.engine.resume(dict(originals[identifier], enabled=False))["status"] == "enabled_verified"

        for root in ("new", "third"):
            backup.write(self.config, dict(original_config, backupRoot=str(b.home / root)))
            self.assertFalse(fallback(ids[0]))
            self.assertIs(show(ids[0])["enabled"], False)
        backup.write(self.config, original_config)
        writer = b.ctx.state_dir / "host-uid.json"
        saved = writer.read_bytes()
        backup.write(writer, dict(uid="f" * 32))
        self.assertFalse(fallback(ids[0]))
        writer.write_bytes(saved)
        db = backup.read(b.db)
        db["automations"][ids[0]]["precheck"]["command"] = "different"
        backup.write(b.db, db)
        self.assertFalse(fallback(ids[0]))
        db["automations"][ids[0]]["precheck"] = originals[ids[0]]["precheck"]
        backup.write(b.db, db)
        self.assertFalse(fallback(ids[1]))
        self.assertTrue(fallback(ids[0]))
        self.assertEqual(show(ids[0]), originals[ids[0]])

    def test_h5_backup_reentry(self):
        b = self.b
        backup.write(b.db, dict(backup.read(b.db), lose_create=True))
        cmd = [*SCHEDULE, "--enable-after-verify"]
        plan = b.call(*cmd)
        failed = b.call(*cmd, "--apply", "--expect-plan-sha", plan["plan_sha256"], rc=1)
        self.assertEqual(failed["receipt"]["status"], "outcome_unknown")
        row, = backup.read(b.db)["automations"].values()
        self.assertIs(row["enabled"], False)
        resumed = b.apply(*cmd)
        self.assertEqual(resumed["receipt"], dict(id=row["id"], status="enabled_verified"))
        db = backup.read(b.db)
        self.assertEqual(list(db["automations"]), [row["id"]])
        actions = [call["args"][1] for call in db["calls"] if call["args"][0] == "automations"]
        self.assertEqual(actions.count("create"), 1)
        self.assertIn("list", actions[actions.index("create") + 1:])
        self.assertEqual(actions[-3:], ["show", "edit", "show"])

    def test_h2_old_writer_and_pending_commit(self):
        b = self.b
        before = self.config.read_bytes()
        plan = b.call(*PATCH, data=self.new)
        command = [*PATCH, "--apply", "--expect-plan-sha", plan["plan_sha256"]]
        with backup.fs.KernelFileLock("run", b.root):
            self.assertEqual(b.call(*command, data=self.new, rc=1)["error"], "OLD_ROOT_BUSY")
        self.assertEqual(self.config.read_bytes(), before)
        backup.write(b.wal, dict(root=str(b.root)))
        self.assertEqual(b.call(*command, data=self.new, rc=1)["error"], "PENDING_COMMIT")
        self.assertEqual(self.config.read_bytes(), before)
        b.wal.unlink()
        self.assertEqual(b.call(*command, data=self.new)["status"], "verified_committed")
        self.assertEqual(backup.read(self.config)["backupRoot"], self.new["backupRoot"])

    def test_h3_disabled_retention(self):
        b = self.b
        old = b.apply(*SCHEDULE)
        patch = b.apply(*PATCH, data=dict(retention=dict(days=42)))
        self.assertIs(patch["scope_boundary_changed"], False)
        self.assertEqual(backup.read(self.config)["retention"]["days"], 42)
        new = b.call(*SCHEDULE)
        self.assertEqual(new["binding_id"], old["binding_id"])
        self.assertEqual(new["existing_id"], old["receipt"]["id"])
        self.assertIs(new["enabled"], False)

    def test_h4_root_and_hosts(self):
        b = self.b
        b.apply(*PATCH, data=dict(hosts=["local", "peer-a"]))
        for update in (self.new, dict(hosts=["local", "peer-b"])):
            before = b.call(*SCHEDULE)
            backup.write(self.config, dict(backup.read(self.config), **update))
            failed = b.call(*SCHEDULE, "--apply", "--expect-plan-sha", before["plan_sha256"], rc=2)
            self.assertEqual(failed["error"], "PLAN_CHANGED")
            after = b.call(*SCHEDULE)
            self.assertNotEqual(after["plan_sha256"], before["plan_sha256"])
            if "backupRoot" in update:
                self.assertNotEqual(after["scope_sha"], before["scope_sha"])
            else:
                self.assertEqual(after["settings"]["hosts"], update["hosts"])
                self.assertNotEqual(after["settings"]["hosts"], before["settings"]["hosts"])
            self.assertEqual(backup.read(b.db)["automations"], {})

    def test_claim_and_read_only(self):
        b = self.b
        b.root.mkdir()
        before = self.config.read_bytes()
        self.assertEqual(b.call("discover")["backup_root_state"], "empty")
        self.assertEqual(b.call("backup", "--dry-run")["collected"], ["alpha", "beta"])
        self.assertEqual(list(b.root.iterdir()), [])
        self.assertEqual(self.config.read_bytes(), before)
        (b.root / "latest").mkdir()
        self.assertEqual(b.call("backup", "--dry-run", rc=1)["error"], "MISSING_STATUS_TABLE")
        self.assertFalse(b.table.exists())
        (b.root / "latest").rmdir()
        b.apply("backup")
        self.assertEqual(set(backup.read(b.table)["bots"]), {"alpha", "beta"})


class ConfigurationTests(Sandbox):
    def test_h3_state_and_empty_config(self):
        for case, schedule, scan, patch in (
            (fleet.FleetTests, None, "setup-scan", dict(modules=dict(skills=True))),
            (backup.BackupTests, SCHEDULE, "discover", dict(retention=dict(days=41))),
        ):
            c = self.fixture(case)
            c.configure()
            command = schedule or c.schedule
            before = c.call(*command)
            alternate = ["--state-dir", c.home / "other"]
            preview = c.call(*PATCH, *alternate, data=patch)
            self.assertIs(preview["scope_boundary_changed"], False)
            after = c.call(*command, *alternate)
            for key in ("scope_sha", "binding_id"):
                self.assertNotEqual(before[key], after[key])
            empty = c.call(scan, "--local-only", "--config-dir", c.home / "empty")
            self.assertEqual(empty["config_state"], "absent")
            self.assertEqual(c.call(scan, "--local-only")["config_state"], "ready")

    def test_h4_ops_hosts_and_overlay(self):
        c = self.fixture(fleet.FleetTests)
        c.configure()
        c.change(hosts=dict(selected=["local", "peer-a"]))
        old = c.call(*c.schedule)
        config = fleet.read(c.active)
        config["hosts"]["selected"] = ["local", "peer-b"]
        fleet.write(c.active, config)
        c.call(*c.schedule, "--apply", "--expect-plan-digest", old["plan_digest"], rc=2)
        fresh = c.call(*c.schedule)
        self.assertEqual(fresh["selected_hosts"], ["local", "peer-b"])
        self.assertNotEqual(fresh["plan_digest"], old["plan_digest"])
        self.assertFalse(fleet.read(c.db)["automations"])
        before = c.active.read_bytes()
        patch = dict(modules=dict(skills=True))
        plan = c.call(*PATCH, data=patch)
        fleet.write(c.overlay, dict(modules=dict(skills=False)))
        result = c.call(*PATCH, "--apply", "--expect-plan-digest", plan["plan_digest"], data=patch, rc=2)
        self.assertIn("drift", result["error"].lower())
        self.assertEqual(c.active.read_bytes(), before)

    def test_h6_pending_recovery(self):
        c = self.fixture(fleet.FleetTests)
        c.configure()
        before = c.active.read_bytes()
        self.assertEqual(c.call("patrol")["status"], "CLEAN")
        self.assertEqual(c.active.read_bytes(), before)
        change = c.change(modules=dict(skills=True))
        path = c.record(change)
        fleet.write(path, dict(fleet.read(path), decision="pending"))
        c.local("blocked")
        c.apply("rollback", "--tx-id", change["tx_id"])
        self.assertEqual(c.active.read_bytes(), before)
        c.local("ready")

    def test_h6_gov_recovery(self):
        for filename in ("overrides.json", "config.json"):
            c = self.fixture(gov.GovernanceTests)
            gov.write(c.conf, c.config)
            gov.write(c.soul, gov.document("old"))
            before = c.soul.read_bytes()
            self.assertEqual(c.cli("soul check --bot alpha")["status"], "checked")
            self.assertEqual(c.soul.read_bytes(), before)
            tx = c.commit("skills sync", "--bot alpha --allow-two-step-swap")["completed"][0]["tx_id"]
            broken = c.conf.with_name(filename)
            broken.write_bytes(b"{")
            c.health("blocked")
            for action in ("rollback", "cleanup-backups"):
                self.assertEqual(c.commit(action, tx)["status"], "verified")
            self.assertEqual(broken.read_bytes(), b"{")
            self.assertEqual((c.live / "SKILL.md").read_bytes(), b"X")

    def test_migration_after_setup(self):
        c = self.fixture(fleet.FleetTests)
        source = c.home / ".codex/skills/demo/SKILL.md"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"original")
        c.configure(skills=True)
        self.assertFalse(c.entity.exists())
        self.assertIsNone(fleet.read(c.active)["migration"])
        for stage in (1, 2):
            c.apply("skills-migrate", "--stage", str(stage))
            self.assertEqual(fleet.read(c.active)["migration"]["stage"], stage)
            self.assertEqual(source.read_bytes(), b"original")


class BackupFaultTests(Sandbox):
    def setUp(self):
        self.case = self.fixture(backup.BackupTests)
        self.case.configure()

    def test_switch_root_after_long_history(self):
        case = self.case
        identifier = case.apply(*SCHEDULE)["receipt"]["id"]
        state = backup.read(case.db)
        state["runs"] = [dict(id=str(n), automationId=identifier, status="completed") for n in range(29)]
        backup.write(case.db, state)
        destination = dict(backupRoot=str(case.home / "new"))
        case.apply(*PATCH, data=destination)
        self.assertEqual(backup.read(case.ctx.config_location)["backupRoot"], destination["backupRoot"])
        calls = [row["args"][:8] for row in backup.read(case.db)["calls"]]
        self.assertIn(["automations", "runs", "--id", identifier, "--limit", "20", "--cursor", "20"], calls)

    def test_second_page_activity_and_cursor_guards(self):
        for fault in ("running", "unknown", "cycle", "limit"):
            pages = []

            def route(args):
                self.assertEqual(args[:6], ["automations", "runs", "--id", "job", "--limit", "20"])
                self.assertEqual(args[6:], ["--cursor", str(len(pages))] if pages else [])
                pages.append(args)
                if len(pages) == 1:
                    return dict(runs=[dict(status="completed")] * 20, nextCursor="1")
                if fault in ("running", "unknown"):
                    return dict(runs=[dict(status=fault)])
                return dict(runs=[], nextCursor="1" if fault == "cycle" else str(len(pages)))

            with self.subTest(fault=fault), patch.object(backup.engine, "run", route):
                with self.assertRaisesRegex(ValueError, "OLD_ROOT_BUSY"):
                    backup.engine.require_idle("job")
                self.assertEqual(len(pages), 100 if fault == "limit" else 2)

    def journal(self, slug):
        case = self.case
        table = backup.read(case.table)
        batch = {}
        for name in (slug, "beta"):
            content = ("new-" + name).encode()
            old = table["bots"]["beta"]["bundle"]
            meta = dict(old["files"]["SOUL.md"], size=len(content), sha256=backup.fs.sha256_bytes(content))
            batch[name] = (dict(old, bot_id=name, files={"SOUL.md": meta}), {"SOUL.md": content})
        stage = backup.storage.stage_root(case.root, table)
        policy = dict(days=1, keepLast=1, maxSnapshots=1)
        commits = backup.storage.prepare(case.root, stage, table, batch, policy, [])
        if slug == "gamma":
            commits[slug]["failed"] = True
        backup.write(case.wal, dict(root=str(case.root), original_sha=backup.fs.sha256_file(case.table),
                                    writer_identity=backup.config.writer(case.ctx),
                                    per_bot_commits=commits, hosts=table["hosts"]))
        return table["bots"].get(slug)

    def replay_conflict(self, slug, previous, witness):
        case = self.case
        writer = backup.config.writer(case.ctx)
        for _ in range(2):
            alerts = []
            backup.storage.replay(case.root, case.wal, writer, alerts)
            self.assertIn(dict(code="MIRROR_SYNC_CONFLICT", slug=slug), alerts)
            self.assertEqual(backup.read(case.table)["bots"].get(slug), previous)
            self.assertTrue(backup.read(case.wal)["per_bot_commits"][slug]["conflict"])
            self.assertEqual(witness.read_bytes(), b"unique mirror version")
            self.assertEqual((case.root / "latest/beta/SOUL.md").read_bytes(), b"new-beta")
        witness.unlink()
        if backup.fs.conflict_path(witness.parent.relative_to(case.root / "latest" / slug)):
            witness.parent.rmdir()
        alerts = []
        backup.storage.replay(case.root, case.wal, writer, alerts)
        self.assertEqual(alerts, [])
        self.assertFalse(case.wal.exists())

    def test_tracked_conflict_removed_at_source(self):
        case = self.case
        source = case.alpha / "memory/item.sync-conflict-device"
        source.parent.mkdir()
        source.write_bytes(b"tracked")
        case.apply("backup")
        source.unlink()
        witness = case.root / "latest/alpha/memory" / source.name
        witness.write_bytes(b"unique mirror version")
        before = backup.read(case.table)["bots"]["alpha"]
        (case.bots / "beta/SOUL.md").write_bytes(b"healthy")
        result = case.apply("backup", rc=10)
        self.assertEqual(result["alerts"], [dict(code="MIRROR_SYNC_CONFLICT", slug="alpha")])
        self.assertEqual(backup.read(case.table)["bots"]["alpha"], before)
        self.assertEqual(witness.read_bytes(), b"unique mirror version")
        self.assertEqual((case.root / "latest/beta/SOUL.md").read_bytes(), b"healthy")
        witness.write_bytes(b"tracked")
        previous = self.journal("alpha")
        witness.write_bytes(b"unique mirror version")
        self.replay_conflict("alpha", previous, witness)
        case.apply("backup")
        self.assertFalse(witness.exists())

    def test_concurrent_conflict_during_publication_and_revert(self):
        case = self.case
        case.apply("backup")
        original = backup.storage.cleanup_mirror
        enumerate_folder = Path.iterdir
        for slug in ("alpha", "gamma"):
            folder = case.root / "latest" / slug
            for index, suffix in enumerate(backup.fs.CONFLICT_SUFFIXES):
                previous = self.journal(slug)
                folder.mkdir(exist_ok=True)
                extra = folder / "extra"
                extra.write_bytes(b"ordinary")
                witness = folder / ("copy" + suffix + "-device")
                if index % 2:
                    witness = witness / "payload"

                injected = threading.Event()

                def write_conflict():
                    injected.set()
                    witness.parent.mkdir(parents=True, exist_ok=True)
                    witness.write_bytes(b"unique mirror version")

                def after_snapshot(path):
                    # Freeze the first listing, then let a real writer add a
                    # conflict before cleanup performs the next enumeration.
                    entries = list(enumerate_folder(path))
                    if path == folder and not injected.is_set():
                        writer = threading.Thread(target=write_conflict)
                        writer.start()
                        writer.join(timeout=5)
                        self.assertFalse(writer.is_alive())
                        self.assertTrue(witness.exists())
                    return iter(entries)

                def cleanup(path, *args, **kwargs):
                    if path != folder:
                        return original(path, *args, **kwargs)
                    with patch.object(Path, "iterdir", after_snapshot):
                        return original(path, *args, **kwargs)

                with self.subTest(slug=slug, suffix=suffix):
                    with patch.object(backup.storage, "cleanup_mirror", cleanup):
                        # Stop injection before manual removal and the final replay.
                        self.replay_conflict(slug, previous, witness)
                    self.assertFalse(extra.exists())
