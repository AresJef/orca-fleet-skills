"""Exercise baseline previews and writes through the isolated public CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE.parents[1] / "tests"))
try:
    import mock_orca
finally:
    sys.path.pop(0)


class BaselineTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.home = home = Path(sandbox.name).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ORCA_", "XDG_"))}
        env.update(HOME=str(home), USERPROFILE=str(home), TMPDIR=str(home),
                   TEMP=str(home), TMP=str(home), APPDATA=str(home / "app"),
                   LOCALAPPDATA=str(home / "local"), XDG_CONFIG_HOME=str(home / "cfg"),
                   XDG_STATE_HOME=str(home / "state"), ORCA_USER_DATA_PATH=str(home / "data"))
        state = mock_orca.scenario()
        state["hosts"] = state["hosts"][:1]
        env.update(mock_orca.install(home / "mock.json", state))
        environment = patch.dict(os.environ, env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        defaults = PACKAGE / "assets/defaults/config.example.json"
        config = json.loads(defaults.read_text(encoding="utf-8"))
        config["modules"].update(skills=False, ai_cli=False, orca_settings=False)
        config["safetyBaseline"] = ["codex"]
        draft = home / "answers.json"
        draft.write_text(json.dumps(config), encoding="utf-8")
        command = ["setup-apply", "--answers-file", draft]
        rc, plan = self.invoke(*command)
        self.assertEqual(rc, 0, plan)
        rc, result = self.invoke(*command, "--apply", "--expect-plan-digest", plan["plan_digest"])
        self.assertEqual(rc, 0, result)
        self.toml = home / ".codex/config.toml"
        self.toml.parent.mkdir(parents=True, exist_ok=True)

    def invoke(self, *args):
        command = [sys.executable, "-I", "-B", PACKAGE / "scripts/fleet_ops.py", *args]
        proc = subprocess.run(command, cwd=self.home, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30)
        self.assertTrue(proc.stdout, proc.stderr)
        return proc.returncode, json.loads(proc.stdout)

    def test_invalid_toml_escape_blocks_preview_and_write(self):
        # JSON allows an escaped slash. TOML basic strings do not.
        original = b'custom = "a\\/b"\napproval_policy = "never"\n'
        self.toml.write_bytes(original)
        if os.name == "posix":
            self.toml.chmod(0o600)
        preview_rc, plan = self.invoke("baseline-apply", "--dry-run")
        # Even if preview wrongly approves the file, exercise the write gate too.
        digest = plan.get("plan_digest", "0" * 64)
        apply_rc, result = self.invoke("baseline-apply", "--apply", "--expect-plan-digest", digest)
        self.assertEqual((preview_rc, apply_rc, self.toml.read_bytes()), (2, 2, original),
                         (plan["status"], result["status"]))

    def test_malformed_toml_vectors(self):
        for raw in (br'"\q"', br'"\uD800"', br'"\U00110000"', b'"\x7f"', b'1\r'):
            with self.subTest(raw=raw):
                original = b"custom = " + raw
                self.toml.write_bytes(original)
                if os.name == "posix":
                    self.toml.chmod(0o600)
                rc, result = self.invoke("baseline-apply")
                self.assertEqual(rc, 2, result)
                self.assertEqual(self.toml.read_bytes(), original)

    def test_preserve_unicode_escapes_crlf_comments_and_json_spacing(self):
        sys.path.insert(0, str(PACKAGE / "scripts"))
        try:
            from _fleet_ops import baseline_ops
        finally:
            sys.path.pop(0)
        raw = b'custom = "\\U0001F600"\r\n# unchanged\r\nflag = true  # keep\r\n'
        result, keys = baseline_ops.patch(raw, {"flag": False}, True)
        self.assertEqual(keys, ["flag"])
        self.assertEqual(result, raw.replace(b"true", b"false"))
        raw = '{"label":"测试", "env": { "flag" : true }, "array":[1,2]}\n'.encode()
        result, keys = baseline_ops.patch(raw, {"env.flag": False}, False)
        self.assertEqual(keys, ["env.flag"])
        self.assertEqual(result, raw.replace(b"true", b"false"))
        for invalid in (b'{"flag":true,}', b'{"flag":1,"flag":2}'):
            with self.assertRaises(ValueError):
                baseline_ops.patch(invalid, {"flag": False}, False)

    def test_quoted_tables_arrays_and_floats(self):
        sys.path.insert(0, str(PACKAGE / "scripts"))
        try:
            from _fleet_ops import baseline_ops as baseline
        finally:
            sys.path.pop(0)
        raw = b'flag = true # keep\r\n[projects."/work/demo"]\r\nargs = ["-y", "a,b", "demo"]\r\nempty = []\r\nscore = -0.25\r\n[a.\'b\'.c]\r\nx = [1.5, false, 2,]\r\n'
        result, changes = baseline.patch(raw, {"flag": False}, True)
        self.assertEqual(changes, ["flag"])
        self.assertEqual(result, raw.replace(b"true", b"false"))

        for bad in [
            rb'["\q"]',
            rb'a=["\uD800"]',
            rb'a=["\q"]',
            b'["\x01"]',
            b"a=1\na=2",
            b'[a]\n["a"]',
            b"a=[1,\n2]",
            b"a={x=1}",
            b"a=[1,,3]",
            b"a=01.5",
            b"a=[1]\n[a.b]",
            b'[a."b"]\n[a.b]',
        ]:
            with self.assertRaises(ValueError, msg=bad):
                baseline.patch(bad, {"flag": True}, True)
