import re
import subprocess
import tempfile
import unittest
from pathlib import Path


def check_ring_attaches_live_and_rejects_restart_and_backlog(tmp_path):
    root = Path(__file__).resolve().parents[1]
    executable = tmp_path / 'ring-test'
    subprocess.run(['gcc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                    '-D_DEFAULT_SOURCE', '-DASCENT_HOSTED',
                    str(root / 'tests/shared-tap-ring-test.c'),
                    str(root / 'receiver/ascent_ring.c'), '-o', str(executable)], check=True)
    output = subprocess.check_output([str(executable), str(tmp_path / 'ring')], text=True)
    lines = output.splitlines()
    assert len(lines) == 3
    assert re.fullmatch(r'TRACKER_TAP \d+ cafe', lines[0])
    assert lines[1:] == ['TRACKER_TAP_RESET', 'TRACKER_TAP_RESET']


class SharedTapRingTest(unittest.TestCase):
    def test_ring_attaches_live_and_rejects_restart_and_backlog(self):
        with tempfile.TemporaryDirectory() as directory:
            check_ring_attaches_live_and_rejects_restart_and_backlog(Path(directory))
