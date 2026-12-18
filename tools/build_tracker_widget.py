"""Build an independent Tracker bench bundle from a committed Git revision."""
import argparse
import ast
import gzip
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
import tarfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    'docs/tracker-widget.md',
    'host/bridge.py',
    'host/cot_xml.py',
    'host/max_widget.py',
    'host/receiver_ingress.py',
    'host/requirements.txt',
    'host/tak_identity.py',
    'host/widget_server.py',
    'host/widget_status.py',
    'receiver/tracker_ingress.c',
    'receiver/ascent_ring.c',
    'receiver/ascent_ring.h',
    'receiver/ascent_sys.h',
    'receiver/ascent_types.h',
    'widget/index.html',
    'widget/tracker.css',
    'widget/tracker.js',
)

AAT_FILES = (
    'host/aat_flash.py', 'host/aat_flash_plan.py', 'host/requirements-aat.txt',
    'docs/crowpanel-build.md', 'tools/build_crowpanel.py',
    'firmware/MatcWire/MatcFrame.h', 'firmware/MatcWire/MatcPanel.h',
    'firmware/MatcWire/MatcSourceList.h', 'firmware/MatcWire/MatcWire.h',
    'firmware/MatcWire/library.properties', 'firmware/crowpanel/crowpanel.ino',
)


MAX_INSTALLER = 'receiver/install-max.sh'
CROWPANEL_IMAGE = 'firmware/crowpanel/tracker-crowpanel-playback-r2.bin'
CONSOLIDATED_FILES = (
    'docs/max-runtime-notices.txt',
    'host/requirements-aat-win-x64.txt', MAX_INSTALLER,
    'receiver/S99ztracker', 'receiver/uart-session',
)
BENCH_ASSETS = (
    ('MAX portable Python runtime', 'ecdfb3c085c96ba6e342936bd0e6390629775bdbee67f2f3e3399ce2078525e3'),
    ('MAX AArch64 tracker-ingress', '9aff06ddd5bfac60d634265e51a16843669329ef63bc7b1064c5285ef39a867c'),
    ('CrowPanel app0', 'b75de1287a272a69e2e0b6c04814918274c5ffdb35e4d0dad126cfe469c37e6d'),
)
CANDIDATE_ASSETS = (('MAX portable Python runtime without external sitecustomize',
                     'de423650269f8539cd3322549f8238b9b9ac7a6b635c5953efb92904bac20a1b'),
                    ('MAX AArch64 candidate tracker-ingress',
                     'fd6e93e0a61098ec9fb6280440857b454592c0f8673960097efc6afa2542e9b9'))


# The current two-way adapter must stay paired with its reviewed AArch64
# build. A legacy candidate is not a replacement for the current source.
def candidate_assets(commit):
    source = git('show', f'{commit}:receiver/tracker_ingress.c')
    digest = sha256(source).hexdigest()
    if digest == 'f4364b60a45b6d54163f733a488eeda7594e2a1faf3e36b657d7fe3345b248b1':
        return (CANDIDATE_ASSETS[0], ('MAX source datagram adapter',
                '10f823de700515d1d2ff683a5367b414c1efe887b345f96a9017fd450c4a8c8c'))
    if digest == '5249e4ed3b943b37c4819571f9649e79d6083761129c9bed19dcf6a7bb531f3d':
        return (CANDIDATE_ASSETS[0], ('MAX optional panel adapter',
                '3f6be0fca699d82544912e84a3177882b0cfbe69d42afa8a056227e5c1ee672e'))
    if digest == 'f5c18c4c6fcfbba99efc36f76a454f85ece5aa20c24b563abdce3338a521eaa0':
        return (CANDIDATE_ASSETS[0], ('MAX panel settings adapter',
                'cc117a88ba47d1575d489dbc8a37db878e8d1ede222d8b5786e8dacab142033c'))
    if digest == 'd0ca73664151412d299a017fb89137c8c231547acf5a31e96f76438419775e37':
        return (CANDIDATE_ASSETS[0], ('MAX two-way station adapter',
                'e8fa9420adb02a497720ea973f05433220e36ee4eec5597f5f9d08822e26f99c'))
    raise ValueError('No verified receiver adapter for this source revision')


def max_payload(runtime, ingress, files, geoid_grid=None):
    result = BytesIO()
    with (gzip.GzipFile(fileobj=result, mode='wb', mtime=0) as compressed,
          tarfile.open(fileobj=compressed, mode='w') as output,
          tarfile.open(fileobj=BytesIO(runtime), mode='r:gz') as dependencies):
        for member in dependencies:
            output.addfile(member, dependencies.extractfile(member) if member.isfile() else None)
        entries = {
            'tracker-ingress': (ingress, 0o700),
            'S99ztracker': (files['receiver/S99ztracker'], 0o700),
            'uart-session': (files['receiver/uart-session'], 0o700),
        }
        if geoid_grid is not None:
            entries['data/egm96_15.gtx'] = geoid_grid, 0o600
        for name in ('bridge', 'cot_xml', 'egm96_grid', 'receiver_ingress', 'tak_identity', 'widget_status'):
            filename = f'host/{name}.py'
            if filename in files:
                entries[filename] = files[filename], 0o600
        for name, (blob, mode) in entries.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(blob)
            entry.mode = mode
            output.addfile(entry, BytesIO(blob))
    return result.getvalue()


def git(*args):
    return subprocess.check_output(('git', '-C', str(ROOT), *args))


def build(output, revision, include_aat_flash=False, consolidated=None, receiver_candidate=None, geoid_grid=None):
    if geoid_grid and not receiver_candidate:
        raise ValueError('A geoid grid requires a receiver candidate')
    if consolidated:
        raise ValueError('The historical consolidated bundle is retired pending firmware privacy review')
    commit = git('rev-parse', '--verify', '--end-of-options', revision + '^{commit}').decode().strip()
    # A caller can select an older revision. Refuse it in every build mode,
    # including monitor-only, rather than reintroducing its retired flash plan.
    plan = ast.parse(git('show', f'{commit}:host/aat_flash_plan.py'))
    assignments = [node for node in plan.body if isinstance(node, ast.Assign) and
                   any(isinstance(target, ast.Name) and target.id == 'APPLICATION_IMAGES'
                       for target in node.targets)]
    try:
        approved_images = ast.literal_eval(assignments[0].value) if len(assignments) == 1 else None
    except (ValueError, TypeError):
        approved_images = None
    if approved_images != {}:
        raise ValueError('The selected revision authorizes firmware without privacy review')
    files = FILES + AAT_FILES if include_aat_flash or consolidated or receiver_candidate else FILES
    if consolidated or receiver_candidate:
        files += CONSOLIDATED_FILES
    try:
        geoid_module = git('show', f'{commit}:host/egm96_grid.py')
    except subprocess.CalledProcessError:
        geoid_module = None
    if geoid_grid and geoid_module is None:
        raise ValueError('Selected revision does not support geoid grids')
    payload = {name: git('show', f'{commit}:{name}') for name in files}
    if b'MatcChoice' in payload.get('firmware/crowpanel/crowpanel.ino', b''):
        for header in ('MatcChoice.h', 'MatcChoiceNvs.h'):
            name = 'firmware/MatcWire/' + header
            payload[name] = git('show', f'{commit}:{name}')
    if geoid_module is not None:
        payload['host/egm96_grid.py'] = geoid_module
    if consolidated or receiver_candidate:
        assets = []
        inputs, pins = (consolidated, BENCH_ASSETS) if consolidated else (receiver_candidate, candidate_assets(commit))
        for path, (label, expected) in zip(inputs, pins, strict=True):
            blob = path.read_bytes()
            if sha256(blob).hexdigest() != expected:
                raise ValueError(f'{label} does not match its pinned asset')
            assets.append(blob)
        runtime, ingress = assets[:2]
        grid = geoid_grid.read_bytes() if geoid_grid else None
        if grid is not None and sha256(grid).hexdigest() != 'c02a6eb70a7a78efebe5adf3ade626eb75390e170bb8b3f36136a2c28f5326a0':
            raise ValueError('EGM96 grid does not match pinned asset')
        payload['receiver/tracker-max-payload.tgz'] = max_payload(runtime, ingress, payload, grid)
        if consolidated:
            payload[CROWPANEL_IMAGE] = assets[2]
    manifest = {
        'id': 'tracker',
        'schema': 'ascent.tracker.bench-bundle.v1',
        'source_commit': commit,
        'files': {name: sha256(blob).hexdigest() for name, blob in payload.items()},
    }
    if receiver_candidate:
        manifest['qualification'] = 'offline-review-candidate; receiver telemetry path unqualified'
    with ZipFile(output, 'x', compression=ZIP_DEFLATED) as archive:
        for name, blob in (*payload.items(), ('tracker-bundle.json', json.dumps(manifest, indent=2).encode() + b'\n')):
            archive.writestr(ZipInfo(name), blob, compress_type=ZIP_DEFLATED)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--revision', default='HEAD')
    parser.add_argument('--include-aat-flash', action='store_true')
    parser.add_argument('--consolidated', type=Path, nargs=3,
                        metavar=('MAX_RUNTIME', 'MAX_INGRESS', 'CROWPANEL_APP'))
    parser.add_argument('--receiver-candidate', type=Path, nargs=2,
                        metavar=('MAX_RUNTIME', 'MAX_INGRESS'),
                        help='Build an offline review candidate without a CrowPanel firmware image')
    parser.add_argument('--geoid-grid', type=Path, help='Pinned public-domain EGM96 GTX grid')
    options = parser.parse_args()
    build(options.output, options.revision, options.include_aat_flash, options.consolidated,
          options.receiver_candidate, options.geoid_grid)
