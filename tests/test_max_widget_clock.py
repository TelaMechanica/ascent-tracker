import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from max_widget import CLOCK_FLOOR, receiver_command, normalize_status
from widget_status import CLOCK_STATE, read_status


class ClockStatusTests(unittest.TestCase):
    def test_invalid_clock_is_explicit_and_expirable(self):
        marker = json.dumps({'schema': CLOCK_STATE, 'observed_at': 1}).encode()
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'status.json'
            path.write_bytes(normalize_status(marker, now=100))
            self.assertEqual(read_status(path, now=101),
                             {'state': 'waiting_for_clock', 'sources': []})
            self.assertEqual(read_status(path, now=106),
                             {'state': 'stale', 'sources': []})

    def test_read_only_default_and_invalid_host_have_no_clock_write(self):
        for clock_sync, epoch in ((False, CLOCK_FLOOR), (True, CLOCK_FLOOR - 1)):
            command = receiver_command(clock_sync, epoch)
            self.assertIn(CLOCK_STATE, command)
            self.assertNotIn('date -u -s', command)
        self.assertIn('date -u -s', receiver_command(True, CLOCK_FLOOR))

    def test_mirror_preserves_source_observation_time(self):
        row = b'{"schema":"ascent.tracker.sources.v1","observed_at":100,"sources":[]}'
        self.assertEqual(normalize_status(row, now=500), row)
        self.assertIsNone(normalize_status(b'{"schema":"unknown"}', now=500))

    @unittest.skipUnless(shutil.which('sh'), 'requires a POSIX shell')
    def test_read_only_receiver_command_distinguishes_clock_from_source_data(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            date = root / 'date'
            date.write_text('#!/bin/sh\nprintf "%s\\n" "$FIXTURE_EPOCH"\n')
            date.chmod(0o700)
            cat = root / 'cat'
            observation = {'schema': 'ascent.tracker.sources.v1',
                           'observed_at': CLOCK_FLOOR, 'sources': []}
            cat.write_text(f"#!/bin/sh\nprintf '%s\\n' '{json.dumps(observation)}'\n")
            cat.chmod(0o700)
            command = receiver_command(False, CLOCK_FLOOR)
            for epoch, expected in ((CLOCK_FLOOR - 1, {'schema': CLOCK_STATE}),
                                    (CLOCK_FLOOR, observation)):
                result = subprocess.check_output(['sh', '-c', command], env={
                    **os.environ, 'PATH': f"{root}{os.pathsep}{os.environ['PATH']}",
                    'FIXTURE_EPOCH': str(epoch),
                })
                self.assertEqual(json.loads(result), expected)
