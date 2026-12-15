"""Offline package assembly. Synthetic bytes exercise every trust boundary."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tools import build_station_widget as station


class StationPackage(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.payloads = {k: k.encode() for k in station.INPUTS}
        for name, data in self.payloads.items():
            (self.root / name).write_bytes(data)
        self.view = b'fixture home view'
        for mock in (
            patch.object(station, 'INPUTS', {k: sha256(v).hexdigest() for k, v in self.payloads.items()}),
            patch.object(station, 'VIEW_DIGEST', sha256(self.view).hexdigest()),
            patch.object(station.build_desktop_view, 'build', return_value=self.view),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def test_paired_release_has_only_the_two_station_components_and_home(self):
        blob = station.build(self.root, self.root)
        self.assertEqual(blob, station.build(self.root, self.root))
        station.build_desktop_view.build.assert_called_with(self.root, revision=station.DESKTOP)
        with ZipFile(BytesIO(blob)) as outer:
            self.assertCountEqual(outer.namelist(), ['widget-package.json', station.PROVIDER, station.BUNDLE])
            self.assertEqual(outer.read(station.PROVIDER), self.view)
            metadata = json.loads(outer.read('widget-package.json'))
            self.assertEqual(metadata, dict(id='tracker', schema='ascent.widget.package.v1',
                                            version=station.VERSION))
            with ZipFile(BytesIO(outer.read(station.BUNDLE))) as bundle:
                self.assertCountEqual(bundle.namelist(), ['bundle.json', *self.payloads])
                doc = json.loads(bundle.read('bundle.json'))
                self.assertEqual(doc['version'], metadata['version'])
                self.assertEqual(doc['profiles'], {'vrx.max.wf': {
                    'files': station.INPUTS, 'source_commit': station.STATION}})
                for name, data in self.payloads.items():
                    self.assertEqual(bundle.read(name), data)

    def test_refuse_changed_receiver_inputs(self):
        for name, data in self.payloads.items():
            path = self.root / name
            path.write_bytes(data + b'changed')
            with self.assertRaisesRegex(ValueError, name):
                station.build(self.root, self.root)
            path.write_bytes(data)

    def test_refuse_changed_desktop(self):
        station.build_desktop_view.build.return_value = b'changed'
        with self.assertRaisesRegex(ValueError, 'Home'):
            station.build(self.root, self.root)

    def test_dual_max_requires_new_settings_and_preserves_home_and_runtime(self):
        def dual():
            return station.build(self.root, self.root, dual_max=True)

        settings = self.root / 'settings.tgz'
        runtime = self.root / 'tracker-max-payload.tgz'
        new = b'new station settings'
        with patch.object(station, 'DUAL_SETTINGS', sha256(new).hexdigest()):
            with self.assertRaisesRegex(ValueError, 'settings.tgz'):
                dual()
            settings.write_bytes(new)
            with self.assertRaisesRegex(ValueError, 'settings.tgz'):
                station.build(self.root, self.root)
            blob = dual()
            self.assertEqual(blob, dual())
            runtime.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'tracker-max-payload.tgz'):
                dual()

        with ZipFile(BytesIO(blob)) as outer:
            name = 'ascent-tracker-0.2.1-bundle.zip'
            self.assertCountEqual(outer.namelist(), ['widget-package.json', station.PROVIDER, name])
            self.assertEqual(outer.read(station.PROVIDER), self.view)
            self.assertEqual(json.loads(outer.read('widget-package.json'))['version'], '0.2.1')
            with ZipFile(BytesIO(outer.read(name))) as bundle:
                self.assertCountEqual(bundle.namelist(), ['bundle.json', settings.name, runtime.name])
                self.assertEqual(bundle.read(runtime.name), self.payloads[runtime.name])
                self.assertEqual(bundle.read(settings.name), new)
                profile = {'source_commit': '45709e7a2468e2e1f45cd2b8ab860f4d693bdbd4',
                           'files': {**station.INPUTS, settings.name: sha256(new).hexdigest()}}
                doc = json.loads(bundle.read('bundle.json'))
                self.assertEqual(doc['version'], '0.2.1')
                self.assertEqual(doc['profiles'], {'vrx.max.wf': profile, 'vrx.max.hf': profile})
