import hashlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

import panel_station as station
from station_msl import Failure


def debug_reply(khz=5745500, *, command=0x0100006b, work=0, result=0):
    header = bytearray(b'\xaa' + struct.pack('<I', 216) + struct.pack('>III', command, work, result))
    checksum = 0xff
    for byte in header:
        checksum ^= byte
    body = bytearray(216)
    body[10] = 23  # Deliberately nonzero, raw code has no mW conversion.
    struct.pack_into('<I', body, 12, khz)
    struct.pack_into('<I', body, 76 + 12, 5820000)
    return bytes(header + bytes([checksum]) + body + b'\xbb')


class PanelRows(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.enterContext(patch.object(station, 'PANEL_ROOT', self.root / 'settings'))
        self.enterContext(patch.object(station, 'widget_reporting', return_value=False))
        self.reporting = Mock(return_value=False)
        self.read = Mock(return_value=dict(home_msl_m=-3.25, running=True, active_home_msl_m=-3.25))
        self.save = Mock(side_effect=AssertionError('unexpected write'))
        self.radio = Mock(return_value=(0, None))
        self.worker = station.PanelSettings(self.read, self.save, self.reporting, self.radio)
        self.identity = self.enterContext(patch.object(station, '_ground_identity', return_value=None))
        self.socket = self.enterContext(patch.object(station.socket, 'socket'))

    def poll(self, nonce=14):
        reply = self.worker.handle(station.message(15, nonce))
        self.assertEqual(len(reply), 57)
        kind, sequence, value, revision = station.unpack(reply)
        self.assertEqual((kind, sequence), (16, nonce))
        self.assertEqual(revision[8:], bytes(24))
        self.assertFalse(revision[4] & 0xf8)
        self.save.assert_not_called()
        return value, revision[:8]

    def select(self, *ids):
        names = [station.FIELD_IDS[n] for n in ids]
        self.assertEqual(station.save_field_layout(names), {'persistent': True, 'fields': names})

    def test_default_without_tracker_and_no_stale_values(self):
        self.assertEqual(self.poll(), (0, bytes([4, 7, 8, 5, 1, 0, 0, 0])))
        self.radio.side_effect = TimeoutError
        self.assertEqual(self.poll(), (0, bytes([4, 7, 8, 5, 0, 0, 0, 0])))
        self.reporting.assert_not_called()
        self.socket.assert_not_called()
        self.read.assert_not_called()
        self.assertFalse(self.worker.replies)

    def test_selectors_and_legacy_are_distinct(self):
        self.assertEqual(station.FIELD_LAYOUT_ROWS, 4)
        self.assertEqual(station.FIELD_IDS, ('none', 'tracker.link', 'tracker.sources', 'tracker.forwarding',
                         'receiver.mode', 'receiver.mcs', 'tracker.msl', 'receiver.frequency', 'receiver.power'))
        self.select(0, 1, 2, 3)
        self.assertEqual(self.poll(), (0, bytes([0, 1, 2, 3, 0, 0, 0, 0])))
        self.reporting.return_value = True
        self.assertIsNone(self.worker.handle(station.message(13, 99)))
        with patch.object(station, 'widget_reporting', return_value=True):
            self.select(3, 2, 1)
        self.assertEqual(self.poll(), (0, bytes([4, 3, 2, 1, 0, 0, 0, 0])))
        self.assertEqual(self.worker.handle(station.message(13, 99)),
                         station.message(14, 99, revision=bytes([3, 2, 1]) + bytes(29)))
        self.radio.assert_not_called()
        self.read.assert_not_called()

    def test_save_rejects_invalid_ids_and_lengths(self):
        for names in (['receiver.mode'] * 3, ['unknown'] * 4, ['none'] * 5, ['none'] * 2):
            with self.assertRaises(ValueError):
                station.save_field_layout(names)
        self.select(0, 0, 0, 0)
        self.assertEqual(self.poll(), (0, bytes(8)))
        self.radio.assert_not_called()

    def test_msl_is_verified_including_negative_and_zero(self):
        self.select(6, 8, 4, 0)
        self.assertEqual(self.poll(), (-3.25, bytes([6, 8, 4, 0, 2, 0, 0, 0])))
        self.read.return_value = dict(home_msl_m=0, running=False, active_home_msl_m=None)
        self.assertEqual(self.poll(), (0, bytes([6, 8, 4, 0, 2, 0, 0, 0])))
        for bad in (True, float('nan'), 4.5, None):
            self.read.return_value = dict(home_msl_m=bad, running=True, active_home_msl_m=7)
            self.assertEqual(self.poll(), (0, bytes([6, 8, 4, 0, 0, 0, 0, 0])))
        self.read.side_effect = Failure('unavailable')
        self.assertEqual(self.poll(), (0, bytes([6, 8, 4, 0, 0, 0, 0, 0])))
        self.radio.assert_not_called()

    def test_saved_panel_layout_does_not_depend_on_station_selectors(self):
        layout = bytes([4, 0, 1, 8])
        with patch.object(station, 'read_field_layout', side_effect=AssertionError), \
                patch.object(self.worker, '_frequency', return_value=5745):
            reply = self.worker.handle(station.message(17, 125, revision=layout))
        self.assertEqual(len(reply), 57)
        kind, seq, elevation, data = station.unpack(reply)
        self.assertEqual((kind, seq, elevation), (18, 125, -3.25))
        self.assertEqual(data, layout + bytes([7, 0]) + struct.pack('<H', 5745) + bytes(24))
        self.assertIsNone(station.read_field_layout())
        self.save.assert_not_called()

    def test_panel_poll_rejects_invalid_selectors_or_reserved_data(self):
        for query in (station.message(17, 0), station.message(17, 1, 1),
                      station.message(17, 1, revision=bytes([0, 0, 9, 0])),
                      station.message(17, 1, revision=bytes(31) + b'x')):
            self.assertIsNone(self.worker.handle(query))
        self.radio.assert_not_called()
        self.read.assert_not_called()
        self.save.assert_not_called()

    def test_bad_queries_and_late_replies(self):
        for query in (station.message(15, 0), station.message(15, 1, 1), station.message(15, 1, 0, bytes([1])),
                      station.message(15, 1)[:-1], station.message(15, 1)[:-4] + bytes(4)):
            self.assertIsNone(self.worker.handle(query))
        self.radio.assert_not_called()
        with patch.object(station.time, 'monotonic', side_effect=[0, 1]):
            self.assertIsNone(self.worker.handle(station.message(15, 1)))

    def test_unlinked_and_invalid_never_attempt_debug(self):
        for raw in (None, False, 255, -1, '2'):
            self.radio.return_value = raw, None
            self.assertEqual(self.poll(), (0, bytes([4, 7, 8, 5, 0, 0, 0, 0])))
        self.identity.assert_not_called()

    def qualify(self):
        exe = self.root / 'ground'
        exe.write_bytes(b'synthetic')
        info = exe.stat()
        self.identity.return_value = (exe, info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns)
        self.enterContext(patch.object(station, 'GROUND_SHA256', hashlib.sha256(b'synthetic').hexdigest()))
        return self.socket.return_value.__enter__.return_value

    def test_frequency_requires_exact_program_and_local_ground(self):
        connection = self.qualify()
        self.select(6, 7, 8, 5)
        self.radio.return_value = 254, None
        packet = debug_reply()
        connection.recv.side_effect = [packet[:3], packet[3:]]
        self.assertEqual(self.poll(), (-3.25, bytes([6, 7, 8, 5, 7, 254]) + struct.pack('<H', 5745)))
        connection.connect.assert_called_once_with(('127.0.0.1', 50000))
        connection.sendall.assert_called_once_with(bytes.fromhex('aa040000000100006b00000000000000003b00000000bb'))
        connection.recv.side_effect = TimeoutError
        self.assertEqual(self.poll(), (-3.25, bytes([6, 7, 8, 5, 3, 254, 0, 0])))

    def test_profile_change_during_read_discards_frequency(self):
        connection = self.qualify()
        self.identity.side_effect = [self.identity.return_value] * 2 + [None]
        connection.recv.return_value = debug_reply()
        self.assertEqual(self.poll(), (0, bytes([4, 7, 8, 5, 1, 0, 0, 0])))

    def test_unknown_ground_never_attempts_debug(self):
        self.qualify()
        with patch.object(station, 'GROUND_SHA256', '0' * 64):
            self.assertEqual(self.poll(), (0, bytes([4, 7, 8, 5, 1, 0, 0, 0])))
        self.assertEqual(self.poll(), (0, bytes([4, 7, 8, 5, 1, 0, 0, 0])))
        self.socket.assert_not_called()

    def test_rejects_invalid_debug(self):
        packet = debug_reply()
        for value in (debug_reply(0), debug_reply(0xffffffff), debug_reply(command=1), debug_reply(work=1),
                      debug_reply(result=1), packet[:-1], packet[:-1] + b'!', packet[:17] + b'!' + packet[18:]):
            self.assertIsNone(station._decode_frequency(value))


class PanelOptions(unittest.TestCase):
    def setUp(self):
        self.build = bytes([1, 1, 5]) + bytes(range(32))
        self.state = bytes([2, 3, 4, 5, 6, 7]) + bytes(range(8)) + bytes(4) + bytes(9)
        self.revision = station._options_document(self.build, self.state)['revision']

    def test_invalid_selection_or_stale_revision_never_writes(self):
        with patch.object(station, '_panel_build', return_value=self.build):
            for expected, selectors in ((None, [0]*9), ('old', [0]*9), (self.revision, [0]*8),
                                        (self.revision, [1]+[0]*8), (self.revision, [0]*8+[9]),
                                        (self.revision, [True]+[0]*8)):
                with patch.object(station, '_options_exchange', return_value=self.state) as ask:
                    with self.assertRaises(ValueError):
                        station.panel_options(expected, selectors)
                    ask.assert_called_once_with(self.build)

    def test_uncertain_save_never_retried(self):
        changed = self.state[:14] + bytes([0, 0, 0, 1]) + bytes(9)
        with patch.object(station, '_panel_build', return_value=self.build):
            for responses in ([self.state, TimeoutError()], [self.state, self.state],
                              [self.state, changed, self.state]):
                with patch.object(station, '_options_exchange', side_effect=responses) as ask:
                    with self.assertRaises((ValueError, TimeoutError)):
                        station.panel_options(self.revision, [0]*9)
                    self.assertEqual(ask.call_count, len(responses))

    def test_full_build_digest_rechecked(self):
        other = self.build[:-1] + b'x'
        with patch.object(station, '_panel_build', side_effect=[self.build, other]), \
                patch.object(station, '_options_exchange', return_value=self.state):
            with self.assertRaisesRegex(ValueError, 'build changed'):
                station.panel_options()
