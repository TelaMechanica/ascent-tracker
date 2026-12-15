import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux receiver installer')
class PanelUpdateTest(unittest.TestCase):
    def test_apply_stopped_reapply_and_restore(self):
        loader = importlib.util.spec_from_file_location('uart_update', ROOT/'receiver/update-panel-uart.py')
        update = importlib.util.module_from_spec(loader)
        loader.loader.exec_module(update)
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            kit = base/'kit'
            device = base/'tracker'
            hook = base/'S99ztracker'
            (device/'host').mkdir(parents=True)
            (kit/'payload/host').mkdir(parents=True)
            (device/'S99ztracker').touch()
            hook.symlink_to(device/'S99ztracker')
            label_code = b'reviewed label-only module'
            label_pin = hashlib.sha256(label_code).hexdigest()
            digests = {}
            original = {}
            for name in ('tracker-ingress', 'host/receiver_ingress.py'):
                old, new = ('old' + name).encode(), ('new' + name).encode()
                (device/name).write_bytes(old)
                (kit/'payload'/name).write_bytes(new)
                digests[name] = hashlib.sha256(new).hexdigest()
                original[name] = hashlib.sha256(old).hexdigest()
            (kit/'manifest.json').write_text(json.dumps(dict(required={}, files=digests)))
            running = True
            def change(action):
                nonlocal running
                running = action == 'start'
            with (patch.multiple(update, ROOT=device, HOOK=hook, HERE=kit, ORIGINAL=original, LABEL_ONLY=label_pin,
                                 RUNTIME=base/'tmp', healthy=lambda current: None,
                                 runtime_state=lambda: (running, None), change_service=change),
                  patch.object(os, 'geteuid', return_value=0), patch.object(os, 'uname', return_value=SimpleNamespace(machine='aarch64'))):
                self.assertEqual(update.install('inspect')['code_state'], 'base')
                self.assertFalse(update.install('apply-stopped')['running'])
                self.assertEqual(update.install('apply-stopped')['code_state'], 'current')
                self.assertEqual(update.install('start')['uart'], 'read-write')
                self.assertTrue(update.install('rollback')['running'])
                for name in original:
                    self.assertEqual(update.sha(device/name), original[name])
                # An intervening, independently installed label fix becomes the
                # baseline of the next upgrade; the original snapshot is retained.
                old_record = json.loads((device/'.panel-uart-rollback.json').read_text())
                label_path = device/'host/receiver_ingress.py'
                label_path.write_bytes(label_code)
                label_path.chmod(0o640)
                running = False
                self.assertEqual(update.install('inspect')['code_state'], 'label-only')
                with self.assertRaisesRegex(ValueError, 'different baseline'):
                    update.install('rollback')
                self.assertEqual(update.install('apply-stopped')['code_state'], 'current')
                new_record = json.loads((device/'.panel-uart-rollback.json').read_text())
                self.assertNotEqual(new_record['directory'], old_record['directory'])
                self.assertEqual((device/new_record['directory']/'receiver_ingress.py').read_bytes(), label_code)
                self.assertEqual(update.install('start')['uart'], 'read-write')
                self.assertEqual(update.install('rollback'), dict(code_state='label-only', running=False, originals_saved=True))
                self.assertEqual(label_path.read_bytes(), label_code)
                self.assertEqual(label_path.stat().st_mode & 0o777, 0o640)
                self.assertEqual(update.sha(device/'tracker-ingress'), original['tracker-ingress'])
                running = True
                # The installed two-way bridge has a separate existing rollback record.
                native = device/'tracker-ingress'
                native.write_bytes(b'station')
                checks = []
                old_bytes = (device/'.panel-uart-rollback.json').read_bytes()
                with patch.object(update, 'STATION_BRIDGE', update.sha(native)), patch.object(update, 'healthy', checks.append):
                    self.assertEqual(update.install('inspect')['code_state'], 'station')
                    self.assertFalse(update.install('apply-stopped')['running'])
                    self.assertEqual(update.install('start')['uart'], 'read-write')
                    self.assertEqual(update.install('rollback')['code_state'], 'station')
                    self.assertEqual(checks, [True, True])
                    self.assertTrue(running)
                    self.assertEqual(native.read_bytes(), b'station')
                    self.assertEqual((device/'.panel-uart-rollback.json').read_bytes(), old_bytes)
                # A third-party change is rejected before touching the running service.
                (device/'tracker-ingress').write_bytes(b'unknown')
                with self.assertRaisesRegex(ValueError, 'unexpected installed file digest'):
                    update.install('apply-stopped')
                self.assertTrue(running)
