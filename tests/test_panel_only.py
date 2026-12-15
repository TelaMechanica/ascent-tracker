"""Status-only provider with no Tracker modules, hardware or network."""
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

import panel_station as panel


# The isolated child has only the station protocol file and standard library.
# Redirect the local socket and replace the physical receiver response.
CHILD = """
import importlib.util, pathlib, sys
root = pathlib.Path(sys.argv[1])
spec = importlib.util.spec_from_file_location('panel_station', root / 'panel_station.py')
station = importlib.util.module_from_spec(spec)
spec.loader.exec_module(station)
station.RUNTIME = root
station.PANEL_ROOT = root / 'layout'
station._ground_identity = lambda: None
def ground(request):
    assert request == station.STATUS_REQUEST
    packet = bytearray(319)
    packet[0] = 0xaa
    packet[1:5] = (300).to_bytes(4, 'little')
    packet[5:9] = request[5:9]
    packet[17] = 255
    for byte in packet[:17]:
        packet[17] ^= byte
    packet[270:272] = bytes((0 if (root / 'offline').exists() else 2, 9))
    packet[-1] = 0xbb
    return bytes(packet)
station._loopback = ground
station.main(['--panel-only'])
"""


@unittest.skipUnless(sys.platform == 'linux', 'Receiver socket fixture')
class PanelOnlyTest(unittest.TestCase):
    def test_no_station_or_widget_files(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copyfile(panel.__file__, root / 'panel_station.py')
        address = str(root / 'panel-station.sock')
        peer = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
        peer.bind(str(root / 'panel-reply.sock'))
        peer.settimeout(2)
        command = [sys.executable, '-IBS', '-c', CHILD, str(root)]
        proc = subprocess.Popen(command, stderr=subprocess.PIPE, text=True)
        try:
            limit = time.monotonic() + 3
            while not Path(address).is_socket():
                if proc.poll() is not None or time.monotonic() > limit:
                    self.fail('Provider did not bind')
                time.sleep(.01)
            # Another provider must not replace the current socket.
            duplicate = subprocess.run(command, capture_output=True, timeout=3)
            self.assertNotEqual(duplicate.returncode, 0)
            self.assertIn(b'BlockingIOError', duplicate.stderr)
            layout = bytes((6, 5, 7, 8)) + bytes(28)
            for sequence, linked in enumerate((True, False, True), start=1):
                if linked:
                    (root / 'offline').unlink(missing_ok=True)
                else:
                    (root / 'offline').touch()
                # No MSL access, even when a previous peer requests a write.
                for kind in (panel.GET, panel.SET, panel.FIELDS):
                    peer.sendto(panel.message(kind, sequence), address)
                peer.sendto(panel.message(panel.PANEL_ROWS, sequence, revision=layout), address)
                kind, echo, metres, fields = panel.unpack(peer.recv(128))
                self.assertEqual((kind, echo, metres), (panel.PANEL_SNAPSHOT, sequence, 0))
                self.assertEqual(fields, layout[:4] + bytes((1, 9) if linked else (0, 0)) + bytes(26))
                peer.sendto(panel.message(panel.REPORT_WITH_BARS, sequence), address)
                self.assertEqual(peer.recv(128), panel.message(panel.WAITING, sequence))
            peer.sendto(panel.message(panel.ROWS, 9), address)
            self.assertEqual(panel.unpack(peer.recv(128))[3][:4], panel.DEFAULT_ROWS)
        finally:
            proc.terminate()
            _, errors = proc.communicate(timeout=3)
            self.assertEqual(proc.returncode, 0, errors)
        self.assertFalse(Path(address).exists())
        self.assertFalse((root / 'layout').exists())

    def test_status_worker_preserves_existing_socket(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copyfile(panel.__file__, root / 'panel_station.py')
        path = root / 'panel-station.sock'
        peer = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
        peer.bind(str(path))
        original = path.lstat()
        command = [sys.executable, '-IBS', '-c', CHILD, str(root)]
        with subprocess.Popen(command, stderr=subprocess.PIPE) as child:
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.terminate()
                child.wait(timeout=2)
                self.fail('A second worker took over an existing socket')
            self.assertNotEqual(child.returncode, 0)
        self.assertEqual(path.lstat().st_ino, original.st_ino)

    def test_status_worker_yields_without_unlinking_successor(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copyfile(panel.__file__, root / 'panel_station.py')
        path = root / 'panel-station.sock'
        command = [sys.executable, '-IBS', '-c', CHILD, str(root)]
        successor = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
        with subprocess.Popen(command, stderr=subprocess.PIPE) as child:
            try:
                deadline = time.monotonic() + 3
                while not path.is_socket():
                    self.assertIsNone(child.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.01)
                path.unlink()
                successor.bind(str(path))
                identity = path.lstat()
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    child.wait(timeout=2)
                self.assertTrue(path.is_socket(), 'Worker removed its successor')
                self.assertEqual(identity.st_ino, path.lstat().st_ino)
                self.assertNotEqual(child.returncode, 0)
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
                    client.sendto(b'probe', str(path))
                successor.settimeout(1)
                self.assertEqual(successor.recv(5), b'probe')
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=2)
