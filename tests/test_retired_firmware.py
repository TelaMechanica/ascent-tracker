from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import aat_flash_plan

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import build_tracker_widget


class RetiredFirmwareTest(unittest.TestCase):
    def test_legacy_crowpanel_image_is_not_flashable(self):
        retired_digest = 'b75de1287a272a69e2e0b6c04814918274c5ffdb35e4d0dad126cfe469c37e6d'
        self.assertNotIn(retired_digest, aat_flash_plan.APPLICATION_IMAGES)
        self.assertFalse(aat_flash_plan.APPLICATION_IMAGES)

    def test_historical_bundle_refused_before_reading_or_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / 'must-not-exist.zip'
            with self.assertRaisesRegex(ValueError, 'retired'):
                build_tracker_widget.build(output, 'HEAD', consolidated=[root / 'missing'] * 3)
            self.assertFalse(output.exists())

    def test_old_revision_refused_in_every_build_mode(self):
        def old_revision(*args):
            if args[0] == 'rev-parse':
                return b'0123456789abcdef0123456789abcdef01234567\n'
            if args[0] == 'show':
                return b'APPLICATION_IMAGES = {"old-digest": "old"}'
            raise AssertionError('unexpected git command')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / 'must-not-exist.zip'
            for mode in ('monitor', 'flash', 'receiver'):
                with self.subTest(mode=mode):
                    options = {'include_aat_flash': mode == 'flash'}
                    if mode == 'receiver':
                        options['receiver_candidate'] = [root / 'missing'] * 2
                    with patch.object(build_tracker_widget, 'git', side_effect=old_revision):
                        with self.assertRaisesRegex(ValueError, 'firmware without privacy review'):
                            build_tracker_widget.build(output, 'old', **options)
                    self.assertFalse(output.exists())

    def test_standalone_sources_exclude_display_firmware_and_media(self):
        root = Path(__file__).resolve().parents[1]
        self.assertFalse((root / 'firmware/max_panel').exists())
        self.assertFalse((root / 'docs/previews').exists())
        self.assertEqual({p.name for p in (root / 'host/station_assets').iterdir()},
                         {'ascent-control-plus.png'})
        for path in build_tracker_widget.CONSOLIDATED_FILES:
            self.assertFalse(path.startswith('firmware/'))
            self.assertTrue((root / path).is_file())
