from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import build_crowpanel as builder


class CrowPanelBuildTests(unittest.TestCase):
    def test_compile_and_inspection_emit_candidate_without_flash_authorization(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for i, (name, version) in enumerate(builder.LIBRARIES.items()):
                lib = root / f'lib-{i}'
                lib.mkdir()
                (lib / 'library.properties').write_text(f'name={name}\nversion={version}\n')

            def compile_candidate(command, **kwargs):
                self.assertEqual(command[:4], ['cli', 'compile', '--fqbn', builder.FQBN])
                target = Path(command[command.index('--build-path') + 1])
                self.assertEqual(Path(command[command.index('--build-cache-path') + 1]),
                                 target.parent / 'core-cache')
                target.mkdir()
                data = bytearray(32)
                data[0] = 0xe9
                data[12:14] = b'\x09\0'
                (target / 'crowpanel.ino.bin').write_bytes(data)

            for inspection, expected in (
                    ('Checksum: 00 (valid)\nValidation hash: 00 (invalid)\n', False),
                    ('Checksum: 00 (valid)\nValidation hash: 00 (valid)\n', True)):
                output = root / f'output-{expected}'
                with (patch.object(builder, 'run', side_effect=[
                            'arduino-cli Version: 0.35.3', '4.5.1\n',
                            '[{"id":"esp32:esp32","installed":"2.0.14"}]', inspection]),
                      patch.object(builder.subprocess, 'run', side_effect=compile_candidate)):
                    if expected:
                        receipt = builder.build('cli', 'inspector', root, output)
                        self.assertFalse(receipt['flash_authorized'])
                        self.assertEqual(receipt['bytes'], 32)
                    else:
                        with self.assertRaises(ValueError):
                            builder.build('cli', 'inspector', root, output)
                        self.assertFalse((output / 'Tracker-CrowPanel-candidate.bin').exists())

    def test_private_build_markers_are_rejected_before_candidate_delivery(self):
        with patch.object(builder.getpass, 'getuser', return_value='fixture-user'):
            with self.assertRaises(ValueError):
                builder.reject_local_identifiers('fixture-user'.encode('utf-16le'))
        with self.assertRaises(ValueError):
            builder.reject_local_identifiers(b'/'.join((b'C:', b'Users', b'LocalOnly', b'probe.cpp')))
