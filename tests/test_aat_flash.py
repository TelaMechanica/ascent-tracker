from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

import aat_flash
import aat_flash_plan


class AatFlashTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.backup = Path(directory.name) / 'recovery.bin'
        self.model = aat_flash.MODEL
        self.expected_mac = aat_flash.board_address(':'.join(f'{byte:02x}' for byte in (2, 0, 0, 0, 0, 1)))
        self.application = b'validated application fixture'
        self.table = b'\0' * aat_flash_plan.PARTITION_TABLE_BYTES
        self.original = b'\xff' * aat_flash.APPLICATION_CAPACITY
        self.loader = Mock(CHIP_NAME=aat_flash.CHIP, secure_download_mode=False)
        self.loader.read_mac.return_value = self.expected_mac
        self.loader.get_secure_boot_enabled.return_value = False
        self.loader.get_flash_encryption_enabled.return_value = False
        self.loader.read_flash.side_effect = [self.table, self.original, self.application]

    def plan(self, writer):
        with (patch.object(aat_flash_plan, 'PARTITION_TABLE_SHA256', sha256(self.table).hexdigest()),
              patch.dict(aat_flash_plan.APPLICATION_IMAGES, {sha256(self.application).hexdigest(): 'fixture'})):
            return aat_flash.write_application(
                self.loader, model=self.model, expected_mac=self.expected_mac,
                application=self.application, backup=self.backup, write_flash=writer)

    def test_backup_precedes_app_only_write_and_readback(self):
        def write(device, options):
            self.assertIs(device, self.loader)
            self.assertEqual(self.backup.read_bytes(), self.original)
            self.assertFalse(options.erase_all)
            self.assertFalse(options.force)
            [(address, payload)] = options.addr_filename
            self.assertEqual(address, aat_flash.APPLICATION_ADDRESS)
            self.assertEqual(payload.read(), self.application)

        result = self.plan(write)
        self.assertTrue(result['readback_verified'])
        self.assertEqual(result['image_name'], 'fixture')
        self.loader.hard_reset.assert_called_once()

    def test_other_board_never_reads_or_writes_flash(self):
        self.loader.read_mac.return_value = (0, 0, 0, 0, 0, 0)
        writer = Mock()
        with self.assertRaises(ValueError):
            self.plan(writer)
        self.loader.read_flash.assert_not_called()
        writer.assert_not_called()

    def test_readback_mismatch_retains_backup_and_does_not_reset(self):
        self.loader.read_flash.side_effect = [self.table, self.original, b'changed']
        with self.assertRaises(OSError):
            self.plan(Mock())
        self.assertEqual(self.backup.read_bytes(), self.original)
        self.loader.hard_reset.assert_not_called()

    def test_existing_backup_is_preserved(self):
        self.backup.write_bytes(b'existing backup')
        writer = Mock()
        with self.assertRaises(FileExistsError):
            self.plan(writer)
        self.assertEqual(self.backup.read_bytes(), b'existing backup')
        writer.assert_not_called()

    def test_port_entry_point_reuses_the_probed_connection(self):
        link = MagicMock()
        active_port = object()
        link.__enter__.return_value = active_port
        serial = SimpleNamespace(Serial=Mock(return_value=link))
        esptool = SimpleNamespace(__version__=aat_flash.ESPTOOL_VERSION,
                                  detect_chip=Mock(return_value=self.loader),
                                  write_flash=Mock())
        self.loader.run_stub.return_value = self.loader
        with (patch.dict(sys.modules, {'serial': serial, 'esptool': esptool}),
              patch.dict(aat_flash_plan.APPLICATION_IMAGES,
                         {sha256(self.application).hexdigest(): 'fixture'}),
              patch.object(aat_flash_plan, 'PARTITION_TABLE_SHA256', sha256(self.table).hexdigest())):
            result = aat_flash.flash_port(
                'com3', model=self.model, expected_mac=self.expected_mac,
                application=self.application, backup=self.backup)
        self.assertTrue(result['readback_verified'])
        serial.Serial.assert_called_once_with('COM3', 115200)
        esptool.detect_chip.assert_called_once_with(port=active_port)
        self.loader.run_stub.assert_called_once()
        esptool.write_flash.assert_called_once()
        link.__exit__.assert_called_once()


class ProbeTest(unittest.TestCase):
    def test_probe_is_read_only_and_resets_selected_target(self):
        device = Mock(CHIP_NAME=aat_flash.CHIP)
        device.read_mac.return_value = (2, 1, 2, 3, 4, 5)
        tool = Mock()
        tool.detect_chip.return_value = device
        serial = MagicMock()
        with patch.object(aat_flash, 'flash_tools', return_value=(tool, serial)):
            info = aat_flash.probe_port('com3', model=aat_flash.MODEL)
            self.assertEqual(info['board_address'], bytes(device.read_mac.return_value).hex(':').upper())
            serial.Serial.assert_called_once_with('COM3', 115200)
            device.hard_reset.assert_called_once()
            device.read_mac.return_value = bytes(6)
            with self.assertRaises(ValueError):
                aat_flash.probe_port('COM3', model=aat_flash.MODEL)
            device.CHIP_NAME = 'other'
            with self.assertRaises(ValueError):
                aat_flash.probe_port('COM3', model=aat_flash.MODEL)
            with self.assertRaises(ValueError):
                aat_flash.probe_port('COM3', model='other')
            tool.write_flash.assert_not_called()
            device.run_stub.assert_not_called()
