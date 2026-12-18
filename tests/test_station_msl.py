import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import station_msl as station


@unittest.skipUnless(sys.platform.startswith('linux'), 'receiver uses Linux procfs and flock')
class StationMslTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        root, runtime, hook, proc = [base / key for key in ('tracker', 'runtime', 'hook', 'proc')]
        overrides = patch.multiple(station, ROOT=root, RUNTIME=runtime, HOOK=hook, PROC=proc)
        overrides.start()
        self.addCleanup(overrides.stop)
        self.config = root / 'position.conf'
        self.pidfile = runtime / 'bridge.pid'
        self.process = proc / '342'
        self.boot_id = proc / 'sys/kernel/random/boot_id'
        self.boot_id.parent.mkdir(parents=True)
        self.boot_id.write_text('e829ca3e-5917-44e1-b212-95dc4b3ed6fe\n')
        self.binary = root / 'python/bin/python3.11'
        self.binary.parent.mkdir(parents=True)
        self.binary.touch()
        self.script = root / 'host/receiver_ingress.py'
        self.script.parent.mkdir()
        self.script.touch()
        service = root / 'S99ztracker'
        service.touch(mode=0o700)
        hook.symlink_to(service)
        runtime.mkdir()
        self.actions = []
        hook_patch = patch.object(station, 'hook', side_effect=self.call_hook)
        self.hook = hook_patch.start()
        self.addCleanup(hook_patch.stop)

    def run_bridge(self, home):
        self.process.mkdir()
        (self.process / 'exe').symlink_to(self.binary)
        self.pidfile.write_text(self.process.name)
        args = [str(self.binary), str(self.script), '--widget-status-json', str(station.RUNTIME / 'status.json')]
        if home is not None:
            args.extend(['--home-msl', str(home)])
        args.extend(['--', 'uart-session'])
        (self.process / 'cmdline').write_bytes(b'\0'.join(os.fsencode(arg) for arg in args) + b'\0')
        (station.RUNTIME / 'status.json').write_text('{}')

    def call_hook(self, action):
        self.actions.append(action)
        if action == 'stop':
            for path in self.process.iterdir():
                path.unlink()
            self.process.rmdir()
            self.pidfile.unlink()
            (station.RUNTIME / 'status.json').unlink()
        else:
            self.run_bridge(station.parse_config(station.read_config())[0])

    def test_wifi_form_and_panel_share_one_revision_and_reject_stale_edits(self):
        from contextlib import closing
        from http.client import HTTPConnection
        from threading import Thread
        from urllib.parse import urlencode

        from tracker_fields import TrackerFields, GET, SET, STORED, CHANGED, SAVED, message, unpack
        from station_page import StationServer
        from test_station_page import Form

        self.config.write_bytes(b'10.00 -23.250 crsf-msl\n')
        self.run_bridge(10.0)
        panel = TrackerFields(station.read_station, station.save_station)
        server = StationServer('127.0.0.1', 0, interface='lo',
                               read=station.read_station, save=station.save_station)
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def page(fields=None):
            host = f'tracker.local:{server.server_port}'
            headers = {'Host': host, 'Origin': 'http://' + host,
                       'Content-Type': 'application/x-www-form-urlencoded'}
            with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=3)) as conn:
                conn.request('GET' if fields is None else 'POST', '/',
                             None if fields is None else urlencode(fields), headers)
                response = conn.getresponse()
                return response.status, Form(response.read().decode()).fields

        status, form = page()
        self.assertEqual((status, form['home']), (200, '10'))
        kind, _, home, revision = unpack(panel.handle(message(GET, 1)))
        self.assertEqual((kind, home), (STORED, 10))
        self.assertEqual(page(dict(form, home='-2.75'))[0], 200)
        self.assertEqual(unpack(panel.handle(message(SET, 2, 15, revision)))[0], CHANGED)
        kind, _, home, revision = unpack(panel.handle(message(GET, 3)))
        self.assertEqual((kind, home), (STORED, -2.75))

        _, stale = page()
        request = message(SET, 4, 0, revision)
        reply = panel.handle(request)
        self.assertEqual(unpack(reply)[:3], (SAVED, 4, 0))
        self.assertEqual(panel.handle(request), reply)
        self.assertEqual(page(dict(stale, home='99'))[0], 409)
        self.assertEqual(page()[1]['home'], '0')
        state = station.read_station()
        self.assertEqual((state['home_msl_m'], state['active_home_msl_m']), (0, 0))
        self.assertEqual(self.actions, ['stop', 'start'] * 2)
        self.assertIn(b'-23.250 crsf-msl', self.config.read_bytes())

    def test_saved_and_active_values_read_back_and_datum_retained(self):
        self.config.write_bytes(b'10.00 -23.250 crsf-msl\n')
        self.run_bridge(10.0)
        initial = station.read_station()
        result = station.save_station(-15.5, initial['revision'])
        self.assertEqual(self.config.read_bytes(), b'-15.5 -23.250 crsf-msl\n')
        self.assertEqual((result['home_msl_m'], result['active_home_msl_m']), (-15.5, -15.5))
        self.assertEqual(self.actions, ['stop', 'start'])
        self.assertTrue(result['running'] and result['crsf_msl'])
        self.assertEqual(station.read_station(), result)
        self.assertEqual(station.save_station(-15.5, result['revision']), result)
        self.assertEqual(self.actions, ['stop', 'start'])
        with self.assertRaisesRegex(station.Failure, 'TRACKER_HOME_CHANGED'):
            station.save_station(2, initial['revision'])

    def test_same_saved_value_repairs_active_drift(self):
        self.config.write_bytes(b'50.00 egm96\n')
        self.run_bridge(None)
        before = station.read_station()
        self.assertIsNone(before['active_home_msl_m'])
        self.assertTrue(before['running'])
        result = station.save_station(50, before['revision'])
        self.assertEqual(result['active_home_msl_m'], 50)
        self.assertEqual(self.config.read_bytes(), b'50.00 egm96\n')

    def test_first_save_while_stopped_preserves_confirmed_zero(self):
        initial = station.read_station()
        self.assertIsNone(initial['home_msl_m'])
        with self.assertRaisesRegex(station.Failure, 'TRACKER_HOME_GEOID_REQUIRED'):
            station.save_station(0, initial['revision'])
        self.assertFalse(self.config.exists())
        with patch.object(station, 'grid_ready', return_value=True):
            result = station.save_station(0, initial['revision'])
        self.assertEqual(self.config.read_bytes(), b'0.0 egm96\n')
        self.assertEqual(result['home_msl_m'], 0)
        self.assertFalse(result['running'])
        self.assertIsNone(result['active_home_msl_m'])
        self.assertEqual(self.actions, [])

    def test_rejected_values_and_revision_leave_config_and_service_alone(self):
        self.config.write_bytes(b'10 egm96\n')
        self.run_bridge(10)
        revision = station.read_station()['revision']
        for value in (True, False, '1\n2', None, 100001, float('inf'), float('nan')):
            with self.subTest(value=value), self.assertRaisesRegex(station.Failure, 'TRACKER_HOME_INVALID'):
                station.save_station(value, revision)
        with self.assertRaisesRegex(station.Failure, 'TRACKER_HOME_INVALID'):
            station.save_station(11, None)
        self.boot_id.write_text('a829ca3e-5917-44e1-b212-95dc4b3ed6fe\n')
        with self.assertRaisesRegex(station.Failure, 'TRACKER_HOME_CHANGED'):
            station.save_station(11, revision)
        self.assertEqual(self.config.read_bytes(), b'10 egm96\n')
        self.assertEqual(self.actions, [])

    def test_restart_failure_restores_previous_saved_and_active_values(self):
        self.config.write_bytes(b'1 egm96\n')
        self.run_bridge(1)
        before = station.read_station()

        def fail_after_start(action):
            self.call_hook(action)
            if action == 'start' and station.read_config() != b'1 egm96\n':
                raise station.Failure('TRACKER_HOME_SERVICE_FAILED')

        self.hook.side_effect = fail_after_start
        with self.assertRaisesRegex(station.Failure, 'TRACKER_HOME_PREVIOUS_RESTORED'):
            station.save_station(2, before['revision'])
        self.assertEqual(station.read_station(), before)
        self.assertEqual(self.config.read_bytes(), b'1 egm96\n')
        self.assertEqual(self.actions, ['stop', 'start', 'stop', 'start'])

    def test_failed_recovery_is_reported(self):
        self.config.write_bytes(b'1 egm96\n')
        self.run_bridge(1)

        def fail_start(action):
            if action == 'start':
                raise station.Failure('TRACKER_HOME_SERVICE_FAILED')
            self.call_hook(action)

        self.hook.side_effect = fail_start
        with self.assertRaisesRegex(station.Failure, 'TRACKER_HOME_ROLLBACK_UNCONFIRMED'):
            station.save_station(5, station.read_station()['revision'])
        self.assertEqual(self.config.read_bytes(), b'1 egm96\n')
        self.assertFalse(station.read_station()['running'])

    def test_read_refuses_corrupt_config_symlink_and_unrecorded_bridge(self):
        for bad in (b'7 egm96\n999\n', b'9 3 unknown\n', b'0 inf\n', b'nan egm96\n', b'\xff\n'):
            self.config.write_bytes(bad)
            with self.subTest(bad=bad), self.assertRaisesRegex(station.Failure, 'TRACKER_HOME_CONFIG_INVALID'):
                station.read_station()
        self.config.unlink()
        self.config.symlink_to(self.boot_id)
        with self.assertRaisesRegex(station.Failure, 'TRACKER_HOME_CONFIG_INVALID'):
            station.read_station()
        self.config.unlink()
        self.run_bridge(None)
        self.pidfile.unlink()
        with self.assertRaisesRegex(station.Failure, 'TRACKER_HOME_STATE_UNVERIFIED'):
            station.read_station()

    def test_honors_acplus_directory_lock(self):
        import fcntl
        revision = station.read_station()['revision']
        lock = os.open(station.ROOT, os.O_DIRECTORY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(station.Failure, 'TRACKER_HOME_BUSY'):
                station.read_station()
            with self.assertRaisesRegex(station.Failure, 'TRACKER_HOME_BUSY'):
                station.save_station(0, revision)
        finally:
            os.close(lock)
        self.assertFalse(self.config.exists())
