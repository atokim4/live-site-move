"""Small helpers. Tests in test_world_*.py need the test servers: python -m world.servers up tool:1-1 test:1-99"""
import json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from livemove.hosts import Host
from livemove.journal import Journal
from world.servers import TOOLS

ROOT = Path(__file__).resolve().parents[1]
PHP = str(TOOLS / "php/php")


def php(code, data=b""):
    r = subprocess.run([PHP, "-r", code], input=data, capture_output=True)
    assert r.returncode == 0, r.stderr + r.stdout
    return r.stdout


class TwoFolders(unittest.TestCase):
    """Two hosts that are only folders on this computer."""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lsm-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.hosts = []
        for n in ("old", "new"):
            (self.tmp / n / "site/public").mkdir(parents=True)
            h = Host(n, {"site_root": str(self.tmp / n / "site"), "control_dir": str(self.tmp / n / "control"), "php": [PHP]})
            h.install()
            self.addCleanup(h.close)
            self.hosts.append(h)
        self.old, self.new = self.hosts
        self.journal = Journal(str(self.tmp / "journal.db"))
        self.addCleanup(self.journal.db.close)
