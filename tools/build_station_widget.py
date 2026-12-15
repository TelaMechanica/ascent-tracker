"""Assemble Tracker Home and both receiver services into one offline review ZIP."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZipFile, ZipInfo

if __package__:
    from . import build_desktop_view
else:
    import build_desktop_view

VERSION = '0.2.0'
DESKTOP = '46c5e91d77ac203e12e0188003b7c7a245607cd5'
STATION = '340dc37a4754c9fdd6170c4c049a1f0f65f7d22e'
VIEW_DIGEST = 'da9bb17c808a3bb72943e772dafda123c515b7f4ffd538569c76835e914a6625'
INPUTS = {
    'tracker-max-payload.tgz': '0c787d5ee16cb3a953f1c0e6a932451efae13b0156fb6cd2d9c3dbf9d5c993ad',
    'settings.tgz': '7ecbb80a9473cf2e31f9764c2b04a5deb88081a8e37ed9723493b242c5a1ddd4',
}
DUAL_VERSION = '0.2.1'
DUAL_STATION = '45709e7a2468e2e1f45cd2b8ab860f4d693bdbd4'
DUAL_SETTINGS = '8528ca3d792bd08828022435e343731bcbdc5ff2c60477c615e402dbcbfbb231'
PACKAGE = f'ascent-tracker-{VERSION}.zip'
PROVIDER = f'ascent-tracker-home-view-{DESKTOP[:7]}.zip'
BUNDLE = f'ascent-tracker-{VERSION}-bundle.zip'


def _zip(files):
    stream = BytesIO()
    with ZipFile(stream, 'w') as archive:
        for name, contents in sorted(files.items()):
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, contents)
    return stream.getvalue()


def build(repo, inputs, *, dual_max=False):
    version = DUAL_VERSION if dual_max else VERSION
    source = DUAL_STATION if dual_max else STATION
    digests = {**INPUTS, 'settings.tgz': DUAL_SETTINGS} if dual_max else INPUTS
    view = build_desktop_view.build(repo, revision=DESKTOP)
    if sha256(view).hexdigest() != VIEW_DIGEST:
        raise ValueError('Tracker Home provider digest mismatch')
    files = {}
    for name, digest in digests.items():
        with (inputs / name).open('rb') as handle:
            data = handle.read(16 * 1024 * 1024 + 1)
        if sha256(data).hexdigest() != digest:
            raise ValueError(f'Station input digest mismatch for {name}')
        files[name] = data
    return assemble(version, source, view, files, dual_max)


def assemble(version, source, view, files, dual_max):
    if sha256(view).hexdigest() != VIEW_DIGEST:
        raise ValueError('Tracker Home provider digest mismatch')
    files = dict(files)
    digests = {key: sha256(blob).hexdigest() for key, blob in files.items()}
    profile = {'source_commit': source, 'files': digests}
    profiles = {'vrx.max.wf': profile}
    if dual_max:
        profiles['vrx.max.hf'] = profile
    bundle = {'schema': 'ascent.receiver_widget_bundle.v1', 'id': 'tracker',
              'version': version, 'profiles': profiles}
    files['bundle.json'] = json.dumps(bundle, sort_keys=True).encode()
    package = {'schema': 'ascent.widget.package.v1', 'id': 'tracker', 'version': version}
    return _zip({PROVIDER: view, f'ascent-tracker-{version}-bundle.zip': _zip(files),
                 'widget-package.json': json.dumps(package, sort_keys=True).encode()})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('inputs', type=Path)
    parser.add_argument('output_directory', type=Path)
    parser.add_argument('--dual-max', action='store_true',
                        help='Build the 0.2.1 WF + HF review package with pinned 0.2.1 settings')
    args = parser.parse_args()
    name = f'ascent-tracker-{DUAL_VERSION}.zip' if args.dual_max else PACKAGE
    blob = build(build_desktop_view.ROOT, args.inputs, dual_max=args.dual_max)
    with (args.output_directory / name).open('xb') as output:
        output.write(blob)
    print(sha256(blob).hexdigest(), name)
