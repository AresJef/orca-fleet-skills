"""Offline multi-host plans and per-process entry cost."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

if __package__:
    from .sandbox import Sandbox, backup, fleet, gov
else:
    from sandbox import Sandbox, backup, fleet, gov

HOSTS = ["local", "host-peer"]


class AdvancedPlans(Sandbox):
    def test_ops(self):
        c = self.fixture(fleet.FleetTests)
        draft = fleet.ops.catalog("config.example")
        draft["hosts"]["selected"] = HOSTS
        draft["skills"] = [draft["examples"]["registration"]]
        fleet.write(c.draft, draft)
        baseline = c.call(*c.setup, "--dry-run")
        overlay = dict(localVenv={"example-skill": draft["examples"]["localVenv"]})
        fleet.write(c.overlay, overlay)
        plan = c.call(*c.setup, "--dry-run")
        self.assertNotEqual(plan["effective_sha256"], baseline["effective_sha256"])
        expected = dict(draft, **overlay)
        self.assertEqual(plan["effective_sha256"], fleet.tx.digest(expected))
        self.assertEqual(plan["hosts"]["selected"], HOSTS)
        self.assertIs(plan["modules"]["safety_baseline"], True)
        self.assertRegex(plan["plan_digest"], "^[a-f0-9]{64}$")
        self.assertFalse(c.active.exists())

    def test_governance(self):
        c = self.fixture(gov.GovernanceTests)
        gov.write(c.bot.parent / "beta/bot.json", dict(id="beta"))
        public = dict(id="public", type="github", repo="fixture/tools", ref="main")
        c.config["templateSources"].append(dict(public, repo="fixture/templates"))
        c.config["skillSources"].append(public)
        c.config.update(hosts=HOSTS, minCliVersions={"fixture": "2.3.1"},
                        templateOverrides={"base": {"from": ["public", "src"], "use": "src"}})
        plan = c.cli("config apply --patch-stdin --dry-run", data=c.config)
        self.assertEqual(plan["status"], "dry_run_ready")
        record = backup.read(Path(plan["plan_file"]))
        digest = record.pop("plan_sha256")
        self.assertEqual(digest, plan["plan_sha256"])
        self.assertEqual(gov.gov.common.compute_plan_sha256(record), digest)
        self.assertEqual(len(record["items"]), 1)
        for key in ("templateSources", "templateOverrides", "minCliVersions", "skillSources", "hosts"):
            self.assertEqual(record["effective"][key], c.config[key])
            self.assertEqual(plan["effective"][key], c.config[key])
        self.assertFalse(c.conf.exists())

    def test_backup(self):
        c = self.fixture(backup.BackupTests)
        self.assertEqual(set(backup.probe.ROOTS), {"SOUL.md", "MEMORY.md", "memory", "skills", "config"})
        binary = b"\x00fixture"
        for folder in (c.alpha, c.bots / "beta"):
            (folder / "MEMORY.md").write_bytes(b"memo")
            (folder / "memory").mkdir()
            (folder / "memory/index.bin").write_bytes(binary)
            backup.write(folder / "config/preferences.json", {})
        data = dict(backupRoot=str(c.root), hosts=HOSTS, retention=dict(days=45, keepLast=5),
                    binaryAllowlist=[dict(relPath="memory/index.bin", sha256=hashlib.sha256(binary).hexdigest())])
        plan = c.call("setup-apply", "--patch-stdin", "--dry-run", data=data)
        digest = plan.pop("plan_sha256")
        self.assertEqual(backup.engine.digest(plan), digest)
        for key in ("hosts", "binaryAllowlist"):
            self.assertEqual(plan["effective"][key], data[key])
        self.assertEqual(plan["effective"]["retention"]["days"], 45)
        self.assertFalse(c.ctx.config_location.exists())


class ColdStarts(Sandbox):
    def test_thirty_rounds(self):
        c = self.fixture(backup.BackupTests)
        scratch = c.home / "scratch"
        scratch.mkdir()
        os.environ.update(TMP=str(scratch), TEMP=str(scratch), TMPDIR=str(scratch))
        for script, scan in ((fleet.SCRIPT, ["setup-scan"]), (gov.SCRIPTS / "gov.py", ["setup", "scan"]),
                             (backup.SCRIPTS / "bot_backup.py", ["discover"])):
            for flags in (scan + ["--local-only"], ["--help"]):
                started = time.monotonic()
                for index in range(30):
                    proc = subprocess.run([sys.executable, "-I", "-B", script, *flags], cwd=c.home,
                                          capture_output=True, timeout=30, check=True)
                    if flags != ["--help"]:
                        payload = json.loads(proc.stdout)
                        self.assertEqual(set(payload), backup.LOCAL_KEYS)
                        self.assertEqual(payload["config_state"], "absent")
                    else:
                        self.assertIn(b"usage:", proc.stdout)
                    if index == 0:
                        expected = proc.stdout
                    self.assertEqual(proc.stdout, expected)
                    self.assertEqual(list(scratch.iterdir()), [])
                print(script.name, flags[-1], "bytes", len(expected), "mean_ms",
                      round((time.monotonic() - started) * 1000 / 30, 2))
