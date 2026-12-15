"""Build a source-pinned MAX UART adapter, read-only label module and recovery worker."""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile

from build_tracker_receiver import build as build_native
from build_tracker_widget import git

# Measured on the two-way station bridge and identical in the cleaned
# source at 942b878. Keep verification independent of retired Git history.
REQUIRED = {
    'receiver/S99ztracker': 'cc203d6197b61b40046f6b2b686b831ccb641ed47d9a401a5c409f02213d5e4c',
    'receiver/uart-session': '71ed7dba68722d25d3671ee36c6fa3652674e965bb3f9659758d03cf28792949',
    'host/bridge.py': 'a78fe01f793108cb4d9c365e548308bcb7916d46aa186c605417b269c3114b13',
    'host/tak_identity.py': 'f6f4aa30d2b1404d346e647f8be000598483bef4b5d2590ef9adaabe0619b841',
    'host/widget_status.py': '1a7afdc43e283d680da932b7db10483fb996b6244235309566e198f103f16a97',
}


def build(output, revision, compiler):
    source = git('rev-parse', '--verify', '--end-of-options', revision + '^{commit}').decode().strip()
    host = 'host/receiver_ingress.py'
    with tempfile.TemporaryDirectory() as d:
        native = Path(d) / 'tracker-ingress'
        build_native(native, source, compiler)
        files = {'payload/tracker-ingress': native.read_bytes(), 'payload/' + host: git('show', f'{source}:{host}')}
    # Hash the fixed helper and hook files against the supported base release.
    required = {}
    for name, digest in REQUIRED.items():
        device = name.removeprefix('receiver/')
        if hashlib.sha256(git('show', f'{source}:{name}')).hexdigest() != digest:
            raise ValueError(f'Unsupported station bridge helper: {name}')
        required[device] = digest
    manifest = dict(source=source, required=required, files={
        name.removeprefix('payload/'): hashlib.sha256(blob).hexdigest() for name, blob in files.items()})
    files['manifest.json'] = json.dumps(manifest, sort_keys=True, indent=2).encode()
    files['station_msl.py'] = git('show', f'{source}:host/station_msl.py')
    files['update.py'] = git('show', f'{source}:receiver/update-panel-uart.py')
    with output.open('xb') as raw, gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as zipped:
        with tarfile.open(fileobj=zipped, mode='w') as archive:
            for name, data in files.items():
                item = tarfile.TarInfo(name)
                item.mode = 0o700 if name == 'payload/tracker-ingress' else 0o600
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--revision', default='HEAD')
    parser.add_argument('--compiler', default='aarch64-linux-gnu-gcc')
    args = parser.parse_args()
    build(args.output, args.revision, args.compiler)
