"""Exercise the shipped UART launcher with a harmless ingress substitute."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


@unittest.skipUnless(Path('/proc/sys/kernel/random/boot_id').exists(), 'Linux receiver shell')
class OptionalPanel(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.request = root / 'after-unload'
        self.lock = root / 'esp/lock'
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        self.token = f'panel-wait-v1:{boot}:{os.getpid()}'
        source = (Path(__file__).resolve().parents[1] / 'receiver/uart-session').read_text()
        for path in ('/tmp/ascent-panel', '/usrdata/ascent/widgets/tracker'):
            source = source.replace(path, str(root))
        self.script = 'pidof() { return 1; }\n' + source.replace('/tmp/esp', str(root / 'esp'))
        stub = root / 'tracker-ingress'
        stub.write_text(f'#!/bin/sh\necho "$@"\nif test -f "{self.lock}"; then echo lease; fi\n')
        stub.chmod(0o700)

    def launch(self):
        output = subprocess.check_output(['sh', '-c', self.script], text=True, timeout=3)
        self.assertFalse(self.lock.exists())
        return output.strip()

    def test_stock(self):
        self.assertEqual(self.launch(), '--no-panel')
        self.assertFalse(self.lock.parent.exists())

    def test_stale_or_closed(self):
        self.request.write_text(self.token)
        self.assertEqual(self.launch(), '--no-panel')
        self.request.write_text(f'panel-wait-v1:old:{os.getpid()}')
        with self.request.open():
            self.assertEqual(self.launch(), '--no-panel')

    def test_live_legacy_handoff_cannot_grant_tracker_ownership(self):
        self.request.write_text(self.token)
        with self.request.open():
            self.assertEqual(self.launch(), '--no-panel')
            self.assertFalse(self.lock.parent.exists())
            self.request.unlink()
            self.request.write_text(self.token)
            self.assertEqual(self.launch(), '--no-panel')
