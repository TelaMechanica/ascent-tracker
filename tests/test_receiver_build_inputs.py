"""Exercise the receiver builders from a single revision without retired refs."""
import hashlib
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import build_panel_uart_update as update
import build_station_settings as station
import build_tracker_widget as widget
sys.path.pop(0)


class ReceiverBuildTests(unittest.TestCase):
    def test_station_inputs_use_only_the_field_worker(self):
        self.assertIn('host/tracker_fields.py', station.FILES)
        self.assertTrue({'host/panel_station.py', 'host/panel_status_session.py',
                         'receiver/panel_status.c'}.isdisjoint(station.FILES))
        supervisor = (ROOT / 'host/station_supervisor.py').read_text()
        self.assertIn("'tracker_fields.py'", supervisor)
        for name in ('receiver/uart-session', 'receiver/tracker_ingress.c',
                     'receiver/S99ztracker', 'host/tracker_fields.py'):
            text = (ROOT/name).read_text()
            for path in ('/dev/ttyS0', '/tmp/esp', 'after-unload', 'panel-reply.sock'):
                self.assertNotIn(path, text)

    def test_update_build_uses_only_the_selected_tree_and_pinned_helpers(self):
        revision = 'a' * 40

        def git(*args):
            if args[0] == 'rev-parse':
                return revision.encode()
            self.assertEqual(args[0], 'show')
            commit, name = args[1].split(':')
            self.assertEqual(commit, revision)
            return (ROOT / name).read_bytes()

        with tempfile.TemporaryDirectory() as tmp, patch.object(update, 'git', git), \
                patch.object(update, 'build_native', lambda p, *_: p.write_bytes(b'fixture')):
            output = Path(tmp) / 'candidate.tgz'
            # A legacy in-place UART update cannot migrate the new
            # launcher. Keep the old tool's pinned rejection intact.
            with self.assertRaisesRegex(ValueError, 'Unsupported station bridge helper: receiver/S99ztracker'):
                update.build(output, revision, 'fixture')
            self.assertFalse(output.exists())
            fixtures = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                        for name in ('receiver/S99ztracker', 'receiver/uart-session')}
            with patch.dict(update.REQUIRED, fixtures):
                update.build(output, revision, 'fixture')
            with tarfile.open(output) as package:
                data = json.load(package.extractfile('manifest.json'))
                self.assertEqual(data['required'], {
                    k.removeprefix('receiver/'): v for k, v in
                    {**update.REQUIRED, **fixtures}.items()})
                self.assertEqual(set(data['files']), {'tracker-ingress', 'host/receiver_ingress.py'})
                self.assertEqual(data['files']['tracker-ingress'], hashlib.sha256(b'fixture').hexdigest())
            with patch.dict(update.REQUIRED, {'receiver/S99ztracker': '0' * 64}):
                with self.assertRaisesRegex(ValueError, 'Unsupported station bridge helper'):
                    update.build(Path(tmp) / 'wrong.tgz', revision, 'fixture')

    def test_current_adapter_cannot_use_legacy_native_binary(self):
        source = (ROOT / 'receiver/tracker_ingress.c').read_bytes()
        with patch.object(widget, 'git', return_value=source):
            runtime, adapter = widget.candidate_assets('fixture')
        self.assertEqual(runtime, widget.CANDIDATE_ASSETS[0])
        self.assertNotEqual(adapter[1], widget.CANDIDATE_ASSETS[1][1])

    def test_unknown_adapter_never_falls_back_to_legacy_binary(self):
        with patch.object(widget, 'git', return_value=b'unrecognized source'):
            with self.assertRaisesRegex(ValueError, 'No verified receiver adapter'):
                widget.candidate_assets('fixture')
