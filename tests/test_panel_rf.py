"""Synthetic Ground replies cross-checked against the independent RPC decoder."""
from functools import reduce
from hashlib import sha256
from operator import xor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch

from ascent_rf_qos import MAX_19_2_17_GROUND_SHA256
from max_rf_rpc import DEBUG_RF, STATUS, Radio
import panel_station as station
from test_panel_rows import debug_reply


def status(local=b'here', peer=b'peer', state=2, mcs=8):
    header = bytearray(STATUS[:18])
    header[1:5] = (300).to_bytes(4, 'little')
    header[9:13] = b'TAG1'
    header[17] = reduce(xor, header[:17], 0xff)
    data = bytearray(300)
    data[6:10], data[252:254], data[254:258] = local, bytes((state, mcs)), peer
    return bytes(header + data + b'\xbb')


class PanelRF(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'ground'
        path.write_bytes(b'simulated 19.2.17')
        stat = path.stat()
        self.exe = path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_ctime_ns
        self.identity = self.enterContext(patch.object(station, '_ground_identity', return_value=self.exe))
        self.exchange = self.enterContext(patch.object(station, '_loopback'))
        self.worker = station.PanelSettings(None, None, reporting=lambda: False)
        self.pin = sha256(path.read_bytes()).hexdigest()

    def test_pins_and_local_values(self):
        self.assertEqual(station.MAX_19_2_17_GROUND_SHA256, MAX_19_2_17_GROUND_SHA256)
        self.assertEqual((station.STATUS_REQUEST, station.DEBUG_REQUEST), (STATUS, DEBUG_RF))
        packet = bytearray(debug_reply(work=2130))
        packet[18 + 76 + 10] = 30
        expected = Radio.decode(packet[18:-1], 0)
        with patch.object(station, 'MAX_19_2_17_GROUND_SHA256', self.pin):
            self.exchange.side_effect = [status(), bytes(packet), status(mcs=0)]
            rf = self.worker.read_rf()
            self.assertEqual(rf, (expected.tx_frequency_khz // 1000, expected.tx_power_raw))
            self.assertEqual((rf.frequency_mhz, rf.ground_tx_power_code), (5745, 23))
            self.assertEqual(self.exchange.call_args_list, [call(STATUS), call(DEBUG_RF), call(STATUS)])
            self.exchange.side_effect = [status(), debug_reply(), status()]
            self.worker.radio = lambda: (8, None)
            fields = station.unpack(self.worker.handle(station.message(station.PANEL_ROWS, 1)))[3]
            self.assertEqual(fields[4:6], bytes((5, 8)))
            self.assertEqual(int.from_bytes(fields[6:8], 'little'), 5745)
            self.assertEqual(fields[8:], bytes(24))

    def test_unknown_or_changed_program(self):
        self.assertEqual(self.worker.read_rf(), (None, None))
        self.exchange.assert_not_called()
        self.identity.return_value = None
        self.assertEqual(self.worker.read_rf(), (None, None))
        self.exchange.assert_not_called()
        with patch.object(station, 'MAX_19_2_17_GROUND_SHA256', self.pin):
            worker = station.PanelSettings(None, None)
            def reply(request):
                if request == DEBUG_RF:
                    self.identity.return_value = None
                    return debug_reply()
                return status()
            self.identity.return_value = self.exe
            self.exchange.side_effect = reply
            self.assertEqual(worker.read_rf(), (None, None))

    def test_link_and_reply_rejection(self):
        with patch.object(station, 'MAX_19_2_17_GROUND_SHA256', self.pin):
            for before in (status(state=0), status(state=1), status(mcs=255),
                           status(peer=bytes(4)), status(local=bytes(4)), status()[:-1]):
                self.exchange.reset_mock()
                self.exchange.side_effect = [before]
                self.assertEqual(self.worker.read_rf(), (None, None))
                self.exchange.assert_called_once_with(STATUS)
            for after in (status(state=0), status(peer=b'next'), status(local=b'next'),
                          status()[:-1], TimeoutError()):
                self.exchange.side_effect = [status(), debug_reply(), after]
                self.assertEqual(self.worker.read_rf(), (None, None))
            for debug in (debug_reply(result=1), debug_reply(command=1), debug_reply(0),
                          debug_reply()[:-1], debug_reply(0xffffffff), TimeoutError()):
                self.exchange.side_effect = [status(), debug, status()]
                self.assertEqual(self.worker.read_rf(), (None, None))

    def test_external_sampler_suppresses_duplicate_rf_read(self):
        worker = station.PanelSettings(None, None, radio=lambda: (3, None), external_rf=True)
        fields = station.unpack(worker.handle(station.message(station.PANEL_ROWS, 8)))[3]
        self.assertEqual(fields[4:], bytes([1, 3]) + bytes(26))
        self.exchange.assert_not_called()
        self.identity.assert_not_called()

    def test_ground_tx_setting_is_separate_from_debug_power(self):
        self.assertIsNone(self.worker.read_ground_tx_setting_dbm())
        self.exchange.assert_not_called()
        worker = station.PanelSettings(None, None)
        request = station.POWER_SETTING_REQUEST
        self.assertEqual(len(request), 20)
        self.assertEqual(request[:9], bytes.fromhex('aa0100000001000008'))
        self.assertEqual(reduce(xor, request[:18]), 0xff)
        self.assertEqual(request[18:], b'\0\xbb')
        header = bytearray(request[:18])
        header[1] = 2
        header[9:13] = b'TAG2'
        header[17] = reduce(xor, header[:17], 0xff)
        with patch.object(station, 'MAX_19_2_17_GROUND_SHA256', self.pin):
            for value in (9, 11, 17, 19, 25, 35, 37):
                self.exchange.return_value = bytes(header) + bytes((0, value, 0xbb))
                self.assertEqual(worker.read_ground_tx_setting_dbm(), value)
                self.exchange.assert_called_once_with(request)
                self.exchange.reset_mock()
            good = bytes(header) + bytes((0, 25, 0xbb))
            for index, replacement in ((0, 1), (1, 3), (8, 9), (13, 1), (17, 0),
                                       (18, 8), (19, 0), (19, 255), (19, 36), (20, 0)):
                bad = bytearray(good)
                bad[index] = replacement
                if index < 17:
                    bad[17] = reduce(xor, bad[:17], 0xff)
                self.exchange.return_value = bytes(bad)
                self.assertIsNone(worker.read_ground_tx_setting_dbm())
            for bad in (TimeoutError(), good[:-1], good + b'!'):
                self.exchange.side_effect = [bad]
                self.assertIsNone(worker.read_ground_tx_setting_dbm())
            self.identity.side_effect = [self.exe, self.exe, None]
            self.exchange.side_effect = [good]
            self.assertIsNone(worker.read_ground_tx_setting_dbm())
