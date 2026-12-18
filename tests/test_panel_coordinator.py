"""Local fixture for coexistence with an idle or UART-free Tracker station."""
import fcntl
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import panel_status_session as session


class CoordinatorLease(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tracker = base/'widgets/tracker'
        self.init = base/'init'
        self.run = base/'tracker'
        self.panel = base/'panel'
        self.proc = base/'proc'
        self.stage = base/'stage'
        self.lock = base/'lock'
        self.install = self.tracker.parent/'.tracker-install.lock'
        self.active = self.init/'S99ztracker'
        self.paused = self.init/'.acplus-tracker-paused'
        self.settings = self.init/'S99ztracker-settings'
        self.ingress = self.tracker/'tracker-ingress'
        self.python = self.tracker/'python/bin/python3.11'
        self.supervisor = self.tracker/'station-settings/current/host/station_supervisor.py'
        self.bridge = self.tracker/'host/receiver_ingress.py'
        self.hook = self.tracker/'station-settings/current/receiver/S99ztracker-settings'
        self.updating = False
        self.children = []
        for d in self.tracker.parent, self.init, self.run, self.panel, self.proc, self.stage:
            d.mkdir(mode=0o700)
        self.stock = [(100, base/'stock')]
        def pidof(command, **kwargs):
            pids = []
            if 'tracker-ingress' in command:
                pids.extend(self.children)
            if 'esp_upgrade' in command and self.updating:
                pids.append('888')
            return subprocess.CompletedProcess(command, 0 if pids else 1, ' '.join(pids).encode())
        self.enterContext(patch.multiple(session, RUNTIME=self.panel, LOCK=self.lock, TRACKER=self.tracker,
                PROC=self.proc, STAGE=self.stage, TRACKER_RUNTIME=self.run, INIT=self.init,
                ABSENT=(self.tracker, self.active, self.paused, self.settings, self.run/'panel-reply.sock'),
                owners=lambda: [] if self.lock.exists() else self.stock,
                stock_owner=lambda: self.stock))
        self.enterContext(patch.object(session.subprocess, 'run', side_effect=pidof))

    def process(self, pid, exe, *args):
        process = self.proc/pid
        process.mkdir()
        (process/'exe').symlink_to(exe)
        (process/'cmdline').write_bytes(b''.join(os.fsencode(a)+b'\0' for a in (exe, *args)))

    def station(self, paused=False):
        self.install.touch()
        for item in self.python, self.ingress, self.supervisor, self.bridge, self.hook, self.tracker/'S99ztracker':
            item.parent.mkdir(parents=True, exist_ok=True)
            item.touch()
        self.settings.symlink_to(self.hook)
        (self.paused if paused else self.active).symlink_to(self.tracker/'S99ztracker')
        self.process('101', self.python, self.supervisor)
        (self.run/'settings.pid').write_text('101\n')
        sock = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
        sock.bind(str(self.run/'panel-station.sock'))
        if not paused:
            self.process('102', self.python, self.bridge, '--', self.tracker/'uart-session')
            (self.run/'bridge.pid').write_text('102\n')
            self.process('103', self.ingress, '--no-panel')
            (self.proc/'103/status').write_text('Name:\ttracker-ingress\nPPid:\t102\n')
            self.children.append('103')

    def denied(self):
        with self.assertRaises((RuntimeError, OSError)):
            with session.lease(lambda: True, coordinator=True):
                self.fail('unverified Tracker state admitted')
        self.assertFalse(self.lock.exists())

    def accepted(self):
        with session.lease(lambda: True, coordinator=True) as (retained, requested):
            self.assertEqual(self.lock.read_text(), f'panel-service-v1:{os.getpid()}:100\n')
            self.assertTrue(retained())
            self.assertFalse(requested())
        self.assertFalse(self.lock.exists())

    def test_absent_default_unchanged_and_stage_rejected(self):
        with session.lease(lambda: True):
            self.assertTrue(self.lock.read_text().startswith('panel-status-v1:'))
        self.accepted()
        (self.stage/'esp_fw_test.bin').touch()
        self.denied()
        (self.stage/'esp_fw_test.bin').unlink()
        self.updating = True
        self.denied()

    def test_running_and_paused_do_not_change_default(self):
        self.station()
        with self.assertRaises(RuntimeError):
            with session.lease(lambda: True):
                self.fail('legacy provider allowed with running Tracker')
        self.accepted()
        self.active.rename(self.paused)
        self.denied()
        self.children.clear()
        (self.run/'bridge.pid').unlink()
        self.accepted()
        self.paused.unlink()
        self.denied()

    def test_paused_and_install_guard(self):
        self.station(paused=True)
        self.accepted()
        with self.install.open() as writer:
            fcntl.flock(writer, fcntl.LOCK_EX)
            self.denied()
        self.install.unlink()
        self.denied()

    def test_conflicting_ownership_and_wrong_process(self):
        self.station()
        for conflict in (self.run/'panel-reply.sock', self.panel/'after-unload',
                         self.tracker.parent/'.tracker-package-retired'):
            conflict.touch()
            self.denied()
            conflict.unlink()
        self.children.append('104')
        self.denied()
        self.children.pop()
        (self.proc/'103/status').write_text('PPid:\t999\n')
        self.denied()
        (self.proc/'103/status').write_text('PPid:\t102\n')
        (self.proc/'103/cmdline').write_bytes(os.fsencode(self.ingress)+b'\0')
        self.denied()
        (self.proc/'103/cmdline').write_bytes(os.fsencode(self.ingress)+b'\0--no-panel\0')
        (self.run/'settings.pid').write_text('102')
        self.denied()
