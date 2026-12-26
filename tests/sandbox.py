"""Use the package suites' isolated homes and offline CLI adapters."""
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


def load(package, filename):
    path = ROOT / "skills" / package / "tests" / filename
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fleet = load("orca-fleet-ops", "test_fleet.py")
backup = load("orca-bot-backup", "test_backup.py")
gov = load("orca-bot-governance", "test_governance.py")


class Sandbox(unittest.TestCase):
    def fixture(self, case):
        instance = case()
        self.addCleanup(instance.doCleanups)
        instance.setUp()
        return instance
