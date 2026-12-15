import hashlib
import panel_station
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import time

from panel_station import (CHANGED, FAILED, GET, PanelSettings, SAVED, SET, SIZE,
                           STORED, UNSET, REPORT, REPORTING, WAITING, REPORT_WITH_BARS,
                           REPORTING_WITH_BARS, message, unpack, widget_reporting, read_ground_status, STATUS_REQUEST)


class PanelStationTest(unittest.TestCase):
    def setUp(self):
        self.home = None
        self.revision = hashlib.sha256(b'initial').digest()
        self.writes = 0
        self.reporting = True
        self.settings = PanelSettings(self.read, self.save, lambda: self.reporting, lambda: (None, None))

    def read(self):
        return dict(home_msl_m=self.home, active_home_msl_m=self.home,
                    running=True, revision=self.revision.hex())

    def save(self, value, revision):
        if revision != self.revision.hex():
            raise ValueError('TRACKER_HOME_CHANGED')
        self.home = value
        self.revision = hashlib.sha256(repr(value).encode()).digest()
        self.writes += 1
        return self.read()

    def test_partial_confirmation_and_replay(self):
        self.assertEqual(message(GET, 1001)[-4:], bytes.fromhex('b2e504db'))
        first = self.settings.handle(message(GET, 10))
        self.assertEqual(unpack(first), (UNSET, 10, 0., self.revision))
        old = self.revision
        request = message(SET, 11, -7.5, old)
        corrupt = request[:-1] + bytes([request[-1] ^ 1])
        for invalid in (corrupt, request[1:], message(GET, 1, 1), message(SET, 0), message(SET, 13, 100001)):
            self.assertIsNone(self.settings.handle(invalid))
        reply = self.settings.handle(request)
        self.assertEqual(unpack(reply), (SAVED, 11, -7.5, self.revision))
        self.assertEqual(self.settings.handle(request), reply)
        self.assertIsNone(self.settings.handle(message(SET, 11, 7.5, old)))
        self.assertEqual(self.writes, 1)
        self.assertEqual(unpack(self.settings.handle(message(SET, 12, -7., old)))[0], CHANGED)
        self.assertEqual(unpack(self.settings.handle(message(GET, 13)))[0], STORED)
        failed = PanelSettings(self.read, lambda v, r: dict(self.read(), active_home_msl_m=200))
        self.assertEqual(unpack(failed.handle(message(SET, 1, self.home, self.revision)))[0], FAILED)

    def test_reporting_does_not_replay_or_evict_settings(self):
        request = message(REPORT, 8)
        self.assertEqual(unpack(self.settings.handle(request)), (REPORTING, 8, 0., bytes([0xff]) + bytes(31)))
        for raw, expected in ((0, 0), (9, 9), (254, 254), (255, 0xff), (-1, 0xff), (True, 0xff)):
            self.settings.radio = lambda: (raw, None)
            self.assertEqual(unpack(self.settings.handle(request))[3][0], expected)
        for mcs, bars, expected in ((None, 0, (255, 0)), (0, None, (0, 255)), (9, None, (9, 255)),
                                    (254, 4, (254, 4)), (None, 5, (255, 255)), (True, False, (255, 255))):
            with self.subTest(mcs=mcs, bars=bars):
                self.settings.radio = lambda: (mcs, bars)
                wire = self.settings.handle(message(REPORT_WITH_BARS, 12))
                self.assertEqual(unpack(wire), (REPORTING_WITH_BARS, 12, 0., bytes(expected) + bytes(30)))
                legacy = unpack(self.settings.handle(request))
                self.assertEqual(legacy, (REPORTING, 8, 0., bytes([expected[0]]) + bytes(31)))
        self.reporting = False
        self.assertEqual(unpack(self.settings.handle(request))[0], WAITING)
        self.assertEqual(unpack(self.settings.handle(message(REPORT_WITH_BARS, 15))),
                         (WAITING, 15, 0., bytes(32)))
        self.assertIsNone(self.settings.handle(message(REPORT_WITH_BARS, 13, 0, self.revision)))
        self.assertIsNone(self.settings.handle(message(REPORT_WITH_BARS, 13, -1)))
        self.assertIsNone(self.settings.handle(message(REPORT, 8, 3.5)))
        self.assertIsNone(self.settings.handle(message(REPORT, 8, 0, self.revision)))
        self.assertIsNone(self.settings.handle(message(REPORTING, 8)))
        save = message(SET, 42, 30., self.revision)
        confirmation = self.settings.handle(save)
        for nonce in range(1, 70):
            self.settings.handle(message(REPORT, nonce))
        self.assertEqual(self.settings.handle(save), confirmation)
        self.assertEqual(self.writes, 1)

    def test_read_linked_rx_mcs_from_fixed_ground_status(self):
        import operator
        from functools import reduce
        from unittest.mock import Mock
        def reply(link=2, mcs=9, command=0x01000000, length=300, result=0):
            header = bytearray(18)
            header[0] = 0xaa
            header[1:5] = length.to_bytes(4, 'little')
            header[5:9] = command.to_bytes(4, 'big')
            header[9:13] = b'TAG1'
            header[13:17] = result.to_bytes(4, 'big')
            header[17] = reduce(operator.xor, header[:17], 0xff)
            body = bytearray(300)
            body[252:254] = bytes((link, mcs))
            return bytes(header + body + b'\xbb')
        packet = reply()
        for label, payload, expected in [
                ('linked', packet, 9), ('zero MCS', reply(mcs=0), 0), ('no MCS', reply(mcs=255), None),
                ('unlinked', reply(link=0), None), ('search', reply(link=1), None),
                ('invalid link', reply(link=9), None), ('short', packet[:-1], None),
                ('header CRC', packet[:17]+b'!'+packet[18:], None), ('footer', packet[:-1]+b'!', None),
                ('wrong command', reply(command=2), None), ('error reply', reply(result=1), None),
                ('unexpected layout', reply(length=290), None)]:
            with self.subTest(label):
                with patch('socket.socket') as create:
                    sock = create.return_value.__enter__.return_value
                    sock.recv.side_effect = [payload[:11], payload[11:], b'']
                    mcs, bars = read_ground_status()
                    self.assertEqual(mcs, expected)
                    self.assertEqual(bars, 0 if label == 'unlinked' else None)
                    sock.connect.assert_called_once_with(('127.0.0.1', 50000))
                    sock.sendall.assert_called_once_with(STATUS_REQUEST)
        with patch('socket.socket') as create, patch('panel_station.time.monotonic', side_effect=[0, .01, .02, .31]):
            create.return_value.__enter__.return_value.recv.side_effect = [packet[:2]]
            self.assertEqual(read_ground_status(), (None, None))
        self.settings.radio = Mock(side_effect=TimeoutError())
        self.assertEqual(unpack(self.settings.handle(message(REPORT_WITH_BARS, 17))),
                         (REPORTING_WITH_BARS, 17, 0., bytes([255, 255])+bytes(30)))
        self.assertEqual(unpack(self.settings.handle(message(REPORT, 18))),
                         (REPORTING, 18, 0., bytes([0xff])+bytes(31)))

    def test_running_widget_with_fresh_zero_source_report(self):
        from station_msl import Failure
        from widget_status import SCHEMA
        with tempfile.TemporaryDirectory() as directory, patch('panel_station.RUNTIME', Path(directory)), \
                patch('station_msl.runtime_state') as state:
            path = Path(directory) / 'status.json'
            state.return_value = True, 0.
            self.assertFalse(widget_reporting())
            def publish(timestamp):
                path.write_text(json.dumps(dict(schema=SCHEMA, observed_at=timestamp, sources=[])))
            publish(time.time() - 60)
            self.assertFalse(widget_reporting())
            publish(time.time())
            self.assertTrue(widget_reporting())
            state.return_value = False, None
            self.assertFalse(widget_reporting())
            state.side_effect = Failure("unverified process")
            self.assertFalse(widget_reporting())

    @unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('cc'), 'Linux UART adapter fixture')
    def test_field_layout_is_read_only_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(panel_station, 'PANEL_ROOT', Path(directory) / 'settings'):
            panel_station.PANEL_ROOT.mkdir(mode=0o700)
            path = panel_station.PANEL_ROOT / 'panel-fields'
            request = message(panel_station.FIELDS, 6)
            with self.assertRaises(ValueError):
                panel_station.save_field_layout(['tracker.start', 'none', 'none'])
            with patch.object(panel_station, 'widget_reporting', return_value=False), self.assertRaises(RuntimeError):
                panel_station.save_field_layout(['none'] * 3)
            self.assertFalse(path.exists())
            self.assertIsNone(self.settings.handle(request))
            for data in (bytes(2), bytes(4), bytes([1, 2, 4])):
                path.write_bytes(data)
                path.chmod(0o600)
                self.assertIsNone(self.settings.handle(request))
            path.write_bytes(bytes(3))
            path.chmod(0o644)
            self.assertIsNone(self.settings.handle(request))
            path.chmod(0o600)
            self.assertEqual(self.settings.handle(request), message(panel_station.FIELD_LAYOUT, 6))
            self.reporting = False
            self.assertIsNone(self.settings.handle(request))
            self.assertEqual(self.writes, 0)

    def test_layout_survives_runtime_removal_without_replaying_values(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / 'settings'
            runtime = base / 'runtime'
            runtime.mkdir()
            with (patch.object(panel_station, 'PANEL_ROOT', root),
                  patch.object(panel_station, 'RUNTIME', runtime),
                  patch.object(panel_station, 'widget_reporting', return_value=True)):
                fields = ['tracker.link', 'none', 'tracker.sources']
                panel_station.save_field_layout(fields)
                shutil.rmtree(runtime)
                offline = PanelSettings(self.read, self.save, lambda: False)
                request = message(panel_station.FIELDS, 40)
                self.assertIsNone(offline.handle(request))
                runtime.mkdir()
                restarted = PanelSettings(self.read, self.save, lambda: True)
                self.assertEqual(unpack(restarted.handle(request))[3][:3], bytes([1, 0, 2]))
                with patch.object(panel_station.os, 'replace', side_effect=OSError), self.assertRaises(OSError):
                    panel_station.save_field_layout(['none'] * 3)
                self.assertEqual(panel_station.read_field_layout(), bytes([1, 0, 2]))
                self.assertEqual([p.name for p in root.iterdir()], ['panel-fields'])
                root.rename(base / 'original')
                root.symlink_to(base / 'original')
                self.assertIsNone(panel_station.read_field_layout())
                with self.assertRaises(OSError):
                    panel_station.save_field_layout(['none'] * 3)

    @unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('cc') and shutil.which('g++'),
                         'Linux UART adapter fixture')
    def test_native_uart_round_trip(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / 'uart'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-D_DEFAULT_SOURCE', '-DASCENT_HOSTED',
                            f'-DTRACKER_RUNTIME_DIR="{directory}"', str(root/'tests/panel-uart-setting-test.c'),
                            str(root/'receiver/ascent_ring.c'), '-o', str(binary)], check=True)
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as worker:
                worker.bind(directory + '/panel-station.sock')
                worker.settimeout(3)
                panel, adapter = socket.socketpair()
                self.addCleanup(panel.close)
                panel.settimeout(3)
                with adapter, subprocess.Popen([binary], stdin=adapter) as process:
                    try:
                        for kind, nonce, elevation in ((GET, 1, 0), (SET, 2, 172.5), (GET, 3, 0), (REPORT, 4, 0),
                                                       (REPORT_WITH_BARS, 5, 0), (panel_station.FIELDS, 6, 0),
                                                       (panel_station.ROWS, 7, 0)):
                            request = message(kind, nonce, elevation, self.revision if kind == SET else bytes(32))
                            def frame(opcode, payload):
                                return (bytes((0xfe, 0xef, opcode, 0, len(payload))) + payload +
                                        sum(payload).to_bytes(2, 'big') + b'\r\n')
                            data = frame(0x72, request)
                            panel.sendall(b'noise' + data[:5])
                            panel.sendall(data[5:])
                            payload, peer = worker.recvfrom(256)
                            self.assertEqual(payload, request)
                            with patch.object(panel_station, 'PANEL_ROOT', Path(directory) / 'settings'):
                                if kind == panel_station.FIELDS:
                                    fields = ['tracker.sources', 'tracker.link', 'tracker.forwarding']
                                    with patch.object(panel_station, 'widget_reporting', return_value=True):
                                        self.assertEqual(panel_station.save_field_layout(fields),
                                                         {'persistent': True, 'fields': fields})
                                reply = self.settings.handle(payload)
                            worker.sendto(reply, peer)
                            expected = frame(0xf2, reply)
                            actual = panel.recv(len(expected), socket.MSG_WAITALL)
                            self.assertEqual(actual, expected)
                            if kind == panel_station.ROWS:
                                self.assertEqual(unpack(actual[5:-4]), (16, 7, 0., bytes([4, 2, 1, 3]) + bytes(28)))
                            if kind == panel_station.FIELDS:
                                self.assertEqual(unpack(actual[5:-4]),
                                                 (14, 6, 0., bytes([2, 1, 3]) + bytes(29)))
                        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
                            client.bind(directory + '/panel-pairing.sock')
                            client.settimeout(2)
                            client.sendto(b'PAIR?', peer)
                            expected = frame(0xf3, b'')
                            self.assertEqual(panel.recv(len(expected), socket.MSG_WAITALL), expected)
                            pairing = bytes([1, 1, 0, 2, 3, 4, 5, 6, 7]) + bytes(12)
                            response = frame(0x73, pairing)
                            panel.sendall(response[:-4] + bytes(4) + response[:4])
                            panel.sendall(response[4:] + response)
                            self.assertEqual(client.recv(64), pairing)
                            client.settimeout(.05)
                            with self.assertRaises(socket.timeout):
                                client.recv(64)
                        from concurrent.futures import ThreadPoolExecutor
                        from panel_station import read_pairing
                        Path(directory, 'panel-pairing.sock').unlink()
                        with patch('panel_station.RUNTIME', Path(directory)), ThreadPoolExecutor(1) as pool:
                            receipt = pool.submit(read_pairing)
                            self.assertEqual(panel.recv(len(expected), socket.MSG_WAITALL), expected)
                            panel.sendall(response)
                            self.assertEqual(receipt.result(timeout=3), {
                                'local': '02:03:04:05:06:07', 'effective': None, 'saved': None,
                                'saved_state': 'absent', 'linked': False})
                            from panel_station import read_recovery, read_panel_status
                            receipt = pool.submit(read_panel_status)
                            self.assertEqual(panel.recv(9, socket.MSG_WAITALL), frame(0xf1, b''))
                            status = bytes([1, 3, 1, 0, 0, 2, 3, 4, 5, 6, 7, 1])
                            answer = frame(0x71, status)
                            panel.sendall(frame(0x71, bytes([1, 2]) + status[2:]) + answer[:-4] + bytes(4))
                            panel.sendall(answer + answer)
                            self.assertEqual(receipt.result(timeout=3), dict(ready=True, forwarding=False,
                                sources=0, local='02:03:04:05:06:07', linked=True))
                            # A legacy MAX ignores the pairing request. Exercise the real
                            # socket timeout and the native bridge's second query. A late
                            # pairing reply must not become evidence of a saved partner.
                            receipt = pool.submit(read_pairing)
                            self.assertEqual(panel.recv(9, socket.MSG_WAITALL), frame(0xf3, b''))
                            self.assertEqual(panel.recv(9, socket.MSG_WAITALL), frame(0xf1, b''))
                            panel.sendall(response + frame(0x71, status[:-1] + bytes([0])))
                            self.assertEqual(receipt.result(timeout=3), {'status_only': dict(
                                ready=True, forwarding=False, sources=0,
                                local='02:03:04:05:06:07', linked=False)})
                            self.assertFalse(Path(directory, 'panel-pairing.sock').exists())
                            self.assertFalse(Path(directory, 'panel-status.sock').exists())
                            # The next capable panel can report pairing without a restart.
                            receipt = pool.submit(read_pairing)
                            self.assertEqual(panel.recv(9, socket.MSG_WAITALL), frame(0xf3, b''))
                            panel.sendall(response)
                            self.assertEqual(receipt.result(timeout=3)['saved_state'], 'absent')
                            for mode, patch_id in ((1, 4), (2, 5), (2, 0)):
                                receipt = pool.submit(read_recovery)
                                query = panel.recv(13, socket.MSG_WAITALL)
                                nonce = query[5:9]
                                self.assertEqual(query, frame(0xf4, nonce))
                                stale = bytes([nonce[0] ^ 1]) + nonce[1:]
                                panel.sendall(frame(0x74, bytes([1, 1, 4]) + stale))
                                reply = frame(0x74, bytes([1, mode, patch_id]) + nonce)
                                panel.sendall(reply[:-4] + bytes(4) + reply + reply)
                                self.assertEqual(receipt.result(timeout=3), {
                                    'mode': 'default' if mode == 1 else 'tracker',
                                    'stock': f'1.18.{patch_id}' if patch_id else None})
                            local = bytes((2, 3, 4, 5, 6, 7))
                            candidate = bytes((2, 3, 4, 5, 6, 8))
                            # The real UART owner must reject stale receipts and
                            # return full settings without exposing panel identity.
                            boot = bytes(range(1, 9))
                            digest = bytes(range(1, 33))
                            original = bytes([2, 3, 4, 6, 0, 4, 7, 8, 5])
                            updated = bytes([11, 10, 6, 0, 4, 1, 2, 3, 6])
                            for save in (False, True):
                                if save:
                                    receipt = pool.submit(panel_station.panel_options, snapshot['revision'],
                                                          list(updated))
                                else:
                                    receipt = pool.submit(panel_station.panel_options)
                                generation = 0
                                for op in ([0, 1, 2, 1, 0] if save else [0, 1, 0]):
                                    query = panel.recv(47 if op else 13, socket.MSG_WAITALL)
                                    payload = query[5:-4]
                                    self.assertEqual(query, frame(0xf8 if op else 0xf6, payload))
                                    if not op:
                                        prefix = bytes([1, 1, 5])
                                        panel.sendall(frame(0x76, prefix + bytes(4) + digest))
                                        panel.sendall(frame(0x76, prefix + payload + digest))
                                        continue
                                    self.assertEqual(payload[:2], bytes([1, op]))
                                    if op == 1:
                                        self.assertEqual(payload[10:], bytes(28))
                                    else:
                                        self.assertEqual(payload[10:], local + boot + bytes(4) + updated + bytes(1))
                                        generation += 1
                                    body = (local + boot + generation.to_bytes(4, 'big') +
                                            (updated if generation else original) + bytes(1) + digest[:8])
                                    panel.sendall(frame(0x78, payload[:2] + bytes(8) + body))
                                    panel.sendall(frame(0x78, payload[:10] + body))
                                snapshot = receipt.result(timeout=3)
                                self.assertEqual(snapshot['generation'], generation)
                                self.assertEqual(snapshot['buttons'] + snapshot['fields'],
                                                 list(updated if save else original))
                                self.assertEqual(snapshot['digest'], digest.hex())
                                self.assertEqual(set(snapshot), {'digest', 'revision', 'factory', 'costume',
                                                                 'generation', 'buttons', 'fields'})
                            token = bytes(range(8))
                            replaced = False
                            receipt = pool.submit(panel_station.replace_peer, local.hex(':'), None,
                                                  candidate.hex(':'))
                            for action in (1, 2, 1):
                                query = panel.recv(47, socket.MSG_WAITALL)
                                payload = query[5:-4]
                                self.assertEqual(query, frame(0xf7, payload))
                                self.assertEqual(payload[:4], bytes([1, action, 0, 0]))
                                self.assertTrue(any(payload[4:12]))
                                if action == 1:
                                    self.assertEqual(payload[12:], bytes(26))
                                    current = candidate if replaced else bytes(6)
                                    response = payload[:12] + token + local + current + bytes(6)
                                else:
                                    self.assertEqual(payload[12:], token + local + bytes(6) + candidate)
                                    replaced = True
                                    response = payload[:26] + candidate + candidate
                                stale = response[:4] + bytes(8) + response[12:]
                                panel.sendall(frame(0x77, stale) + frame(0x77, response))
                            self.assertEqual(receipt.result(timeout=3),
                                             dict(panel=local.hex(':').upper(), peer=candidate.hex(':').upper()))
                            self.assertFalse(Path(directory, 'panel-peer.sock').exists())
                        self.assertEqual(self.home, 172.5)
                    finally:
                        panel.close()
                        process.terminate()

class LegacyStatusTest(unittest.TestCase):
    def test_peer_replacement_rejects_stale_review_and_never_retries_write(self):
        local = bytes((2, 3, 4, 5, 6, 7))
        candidate = bytes((2, 3, 4, 5, 6, 8))
        original = bytes((2, 3, 4, 5, 6, 9))
        inspect = (local, original, bytes(range(8)))
        with patch('panel_station._peer_exchange', return_value=inspect) as exchange:
            with self.assertRaises(ValueError):
                panel_station.replace_peer(local.hex(':'), None, candidate.hex(':'))
            exchange.assert_called_once_with(1)
        for failure in (TimeoutError(), RuntimeError(), ValueError()):
            with patch('panel_station._peer_exchange', side_effect=[inspect, failure, inspect]) as exchange:
                with self.assertRaisesRegex(RuntimeError, 'not confirmed'):
                    panel_station.replace_peer(local.hex(':'), original.hex(':'), candidate.hex(':'))
                self.assertEqual([c.args[0] for c in exchange.call_args_list], [1, 2, 1])
        with patch('panel_station._peer_exchange', return_value=inspect):
            with self.assertRaisesRegex(RuntimeError, 'readback differs'):
                panel_station.replace_peer(local.hex(':'), original.hex(':'), candidate.hex(':'))

    def test_status_fallback_after_pairing_timeout(self):
        from panel_station import read_pairing
        reply = bytes([1, 3, 1, 1, 0, 2, 3, 4, 5, 6, 7, 0])
        with patch('panel_station._panel_query', side_effect=[socket.timeout(), reply]):
            self.assertEqual(read_pairing(), {'status_only': dict(ready=True, forwarding=True,
                sources=0, local='02:03:04:05:06:07', linked=False)})

    def test_no_partner_inference(self):
        from panel_station import decode_panel_status
        reply = bytes([1, 3, 0]) + bytes(9)
        self.assertEqual(decode_panel_status(reply), dict(ready=False, forwarding=False,
                         sources=0, local=None, linked=False))
        for invalid in (reply[:-1], reply + b'x', reply[:-1] + b'\x01',
                        bytes([1,3,1,1,2,3]) + bytes(6), bytes([1,3,2]) + bytes(9)):
            with self.assertRaises(ValueError):
                decode_panel_status(invalid)
