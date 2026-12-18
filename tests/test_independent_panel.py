"""Exercise the station and native ingress with a disposable independent panel peer."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import panel_station as panel
import tracker_fields as fields


# Keep HTTP, radio and Wi-Fi out of the fixture. Run the real station loop,
# message decoder, settings revision checks and reply cache.
STATION = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import tracker_fields as p
import station_msl as s
p.RUNTIME = Path(sys.argv[2])
p.PANEL_PEER = Path(sys.argv[3])
state = dict(home_msl_m=10., running=True, active_home_msl_m=10., revision='ab'*32)
s.read_station = lambda: state
def save(value, rev):
    if rev != state['revision']:
        raise ValueError('TRACKER_HOME_CHANGED')
    state.update(home_msl_m=value, active_home_msl_m=value, revision='cd'*32)
    return state
s.save_station = save
settings = p.TrackerFields(s.read_station, s.save_station, lambda: True)
p.TrackerFields = lambda *args: settings
p.serve()
"""

# The ingress runs its ordinary --no-panel main loop. Replace packet sockets
# and the shared ring with idle inputs. Real Unix datagrams carry the tracks.
STUBS = """
#include <sys/socket.h>
#include "ascent_ring.h"
int __real_socket(int, int, int);
int __wrap_socket(int family, int type, int protocol) {
    if (family == AF_PACKET) return __real_socket(AF_UNIX, SOCK_DGRAM, 0);
    return __real_socket(family, type, protocol);
}
unsigned __wrap_if_nametoindex(const char *name) { (void)name; return 0; }
int __wrap_a_ring_reader_attach(a_ring_reader *r) { (void)r; return 0; }
"""


class FieldContract(unittest.TestCase):
    def test_only_elevation_and_source_liveness(self):
        read, save = Mock(), Mock()
        reporting = Mock(return_value=False)
        worker = fields.TrackerFields(read, save, reporting)
        for kind in set(range(256)) - {1, 2, 8}:
            self.assertIsNone(worker.handle(panel.message(kind, 12)))
        for data in (panel.message(1, 12, 2), panel.message(8, 12, 2),
                     panel.message(1, 12, revision=b'x' * 32),
                     panel.message(8, 12, revision=b'x' * 32),
                     panel.message(2, 0), panel.message(2, 12)[:-1],
                     panel.message(2, 12)[:-4] + bytes(4)):
            self.assertIsNone(worker.handle(data))
        read.assert_not_called()
        save.assert_not_called()
        reporting.assert_not_called()
        self.assertEqual(worker.handle(panel.message(8, 12)), panel.message(10, 12))
        reporting.return_value = True
        self.assertEqual(worker.handle(panel.message(8, 12)), panel.message(9, 12))

    def test_get_refreshes_without_evicting_save(self):
        state = dict(home_msl_m=5., active_home_msl_m=5., running=True, revision='cd'*32)
        save = Mock(return_value=state)
        worker = fields.TrackerFields(lambda: state, save)
        change = panel.message(2, 11, 5., bytes.fromhex('ab'*32))
        receipt = worker.handle(change)
        self.assertEqual(receipt, panel.message(5, 11, 5., bytes.fromhex('cd'*32)))
        for seq in range(20, 60):
            self.assertEqual(panel.unpack(worker.handle(panel.message(1, seq)))[:3], (4, seq, 5.))
        state.update(home_msl_m=0., active_home_msl_m=0.)
        self.assertEqual(panel.unpack(worker.handle(panel.message(1, 20)))[:3], (4, 20, 0.))
        state.update(active_home_msl_m=1.)
        self.assertEqual(worker.handle(panel.message(1, 20)), panel.message(6, 20))
        self.assertEqual(worker.handle(change), receipt)
        self.assertIsNone(worker.handle(panel.message(2, 11, 2.)))
        save.assert_called_once_with(5., 'ab'*32)


@unittest.skipUnless(sys.platform == 'linux', 'Linux receiver')
class IndependentPanel(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runtime = self.base / 'tracker'
        self.display = self.base / 'panel'
        for d in self.runtime, self.display:
            d.mkdir(mode=0o700)
        self.peer = self.display / 'tracker.sock'
        self.station = self.runtime / 'panel-station.sock'
        self.source = self.runtime / 'panel-track.sock'
        self.repo = Path(__file__).resolve().parents[1]

    def bind(self, path):
        sock = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
        sock.bind(str(path))
        path.chmod(0o600)
        sock.settimeout(1.)
        return sock

    def start(self, *argv, ready):
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE)
        def cleanup():
            proc.stdin.close()
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=3)
        self.addCleanup(cleanup)
        deadline = time.monotonic() + 3
        while not ready.is_socket():
            self.assertIsNone(proc.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        return proc

    def test_shared_settings_and_private_peer(self):
        self.start(sys.executable, '-IB', '-c', STATION, self.repo/'host', self.runtime, self.peer,
                   ready=self.station)
        sock = self.bind(self.peer)
        def ask(request):
            sock.sendto(request, str(self.station))
            reply, sender = sock.recvfrom(128)
            self.assertEqual(sender, str(self.station))
            return panel.unpack(reply)

        other = self.bind(self.display/'unrelated.sock')
        other.settimeout(.08)
        old = bytes.fromhex('ab'*32)
        change = panel.message(panel.SET, 2, -4.25, old)
        other.sendto(change, str(self.station))
        with self.assertRaises(socket.timeout):
            other.recv(128)
        sock.settimeout(.08)
        for path, mode in ((self.display, 0o700), (self.peer, 0o600)):
            path.chmod(mode | 0o077)
            with self.assertRaises(socket.timeout):
                ask(change)
            path.chmod(mode)
        sock.settimeout(1.)
        self.assertEqual(ask(panel.message(panel.GET, 1)), (panel.STORED, 1, 10., old))
        reply = ask(change)
        self.assertEqual(reply, (panel.SAVED, 2, -4.25, bytes.fromhex('cd'*32)))
        sock.close()
        self.peer.unlink()
        sock = self.bind(self.peer)
        self.assertEqual(ask(change), reply)
        self.assertEqual(ask(panel.message(panel.SET, 3, 0, old))[0], panel.CHANGED)
        self.assertEqual(ask(panel.message(panel.GET, 4))[2], -4.25)
        for kind in (11, 13, 15, 17):
            sock.sendto(panel.message(kind, 5), str(self.station))
        self.assertEqual(ask(panel.message(8, 6)), (9, 6, 0., bytes(32)))
        self.assertFalse((self.runtime/'panel-reply.sock').exists())

    def test_options_on_private_service(self):
        with patch.object(panel, 'RUNTIME', self.display), ThreadPoolExecutor(1) as pool:
            owner = self.bind(self.display/'panel-reply.sock')
            future = pool.submit(panel.read_panel_status)
            request, path = owner.recvfrom(32)
            self.assertEqual((request, path), (b'STAT?', str(self.display/'panel-status.sock')))
            owner.sendto(bytes([1,3,1,1,4,2,3,4,5,6,7,1]), path)
            self.assertEqual(future.result(timeout=3)['sources'], 4)
            self.assertFalse(Path(path).exists())
        for action in (12, 13):
            self.assertTrue(panel._valid_options(bytes([action]*5 + [4,7,8,5])))
            self.assertFalse(panel._valid_options(bytes([0]*5 + [action,7,8,5])))
        self.assertFalse(panel._valid_options(bytes([14]*5 + [4,7,8,5])))

    @unittest.skipUnless(shutil.which('cc'), 'native ingress fixture')
    def test_source_delivery_across_panel_restarts_and_backpressure(self):
        source = self.repo/'receiver'
        stub = self.base/'stubs.c'
        stub.write_text(STUBS)
        binary = self.base/'ingress'
        subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-D_DEFAULT_SOURCE',
                        '-DASCENT_HOSTED','-I',source, f'-DTRACKER_RUNTIME_DIR="{self.runtime}"',
                        f'-DINDEPENDENT_PANEL_DIR="{self.display}"',
                        source/'tracker_ingress.c', source/'ascent_ring.c', stub,
                        '-Wl,--wrap=socket,--wrap=if_nametoindex,--wrap=a_ring_reader_attach',
                        '-o',binary], check=True)
        self.assertNotIn(b'/dev/ttyS0', binary.read_bytes())
        self.assertEqual(subprocess.run([binary], timeout=3).returncode, 2)
        proc = self.start(binary,'--no-panel',ready=self.source)
        def record(source_id):
            return bytes((1,source_id,0,0,0,250,0)) + bytes(25) + bytes((1,42)) + bytes(95)
        def send(data):
            proc.stdin.write(data)
            proc.stdin.flush()

        send(record(1))
        time.sleep(.05)
        sock = self.bind(self.peer)
        send(record(0) + bytes(129) + record(2))
        self.assertEqual(sock.recvfrom(200), (record(2), str(self.source)))
        self.assertEqual(self.source.stat().st_mode & 0o777, 0o600)
        self.peer.chmod(0o666)
        send(record(3))
        sock.settimeout(.08)
        with self.assertRaises(socket.timeout):
            sock.recv(200)
        self.peer.chmod(0o600)
        send(record(4)*30)
        time.sleep(.08)
        sock.close()
        self.peer.unlink()
        send(record(5))
        time.sleep(.05)
        sock = self.bind(self.peer)
        send(record(6))
        self.assertEqual(sock.recvfrom(200), (record(6), str(self.source)))
        self.assertFalse((self.runtime/'panel-reply.sock').exists())
        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertFalse(self.source.exists())
