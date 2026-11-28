"""Shared test support: import tina from TINA/ and isolate its log root."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'TINA'))

import tina  # noqa: E402

PY = sys.executable

# Spawns a grandchild, records its pid in the file given as argv[1], sleeps.
SPAWN_GRANDCHILD = (
    'import subprocess, sys, time; '
    'g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]); '
    'open(sys.argv[1], "w").write(str(g.pid)); time.sleep(60)')


def pid_dead(pid, wait=5.0):
    """True once `pid` is gone (or a zombie), polling up to `wait` seconds."""
    end = time.monotonic() + wait
    while True:
        try:
            os.kill(pid, 0)
            with open(f'/proc/{pid}/stat') as fh:
                if fh.read().rsplit(')', 1)[1].split()[0] == 'Z':
                    return True
        except (ProcessLookupError, FileNotFoundError):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.1)


def read_pid(path, wait=10.0):
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            return int(Path(path).read_text())
        except (FileNotFoundError, ValueError):
            time.sleep(0.05)
    raise AssertionError(f'no pid written to {path}')


class TinaTestCase(unittest.TestCase):
    """Every test logs into a temp dir — never the real TINA/logs/."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix='tina-test-')
        cls.tmp = Path(cls._tmp.name)
        cls._orig_log_root = tina.get_log_root()
        tina.set_log_root(cls.tmp / 'logs')
        # Defence in depth: anything defaulting to ~/.claude/CLAUDE.md lands
        # in the temp dir, never the user's real file.
        cls._orig_home = os.environ.get('HOME')
        os.environ['HOME'] = str(cls.tmp / 'home')
        # The ad hoc store follows TINA_HOME; the session id comes from the
        # environment (CLAUDE_CODE_SESSION_ID is set inside Claude Code), so
        # pin both: tests must never touch the real ~/.tina, and session
        # counts must not depend on who runs the suite.
        cls._orig_env = {k: os.environ.get(k) for k in ('TINA_HOME', 'TINA_SESSION_ID')}
        os.environ['TINA_HOME'] = str(cls.tmp / 'tina-home')
        os.environ['TINA_SESSION_ID'] = 'test-session'

    @classmethod
    def tearDownClass(cls):
        tina.set_log_root(cls._orig_log_root)
        for k, v in cls._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if cls._orig_home is None:
            os.environ.pop('HOME', None)
        else:
            os.environ['HOME'] = cls._orig_home
        cls._tmp.cleanup()
