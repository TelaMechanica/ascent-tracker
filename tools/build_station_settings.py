"""Build the receiver-local settings update from a committed Tracker revision."""
import argparse
import gzip
import hashlib
import io
from pathlib import Path
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]
WHEELS = {
    'ifaddr-0.2.0-py3-none-any.whl': '085e0305cfe6f16ab12d72e2024030f5d52674afad6911bb1eee207177b8a748',
    'zeroconf-0.154.0-cp311-cp311-manylinux2014_aarch64.manylinux_2_17_aarch64.manylinux_2_28_aarch64.whl':
        '960d0fbb3ab5e8142b38a1a23a55b940aaa913ed6b28f0f472aa0e8fcb555964',
}
FILES = ('host/station_msl.py', 'host/station_page.py', 'host/station_supervisor.py',
         'host/tracker_fields.py', 'receiver/S99ztracker-settings')


def build(output, wheels, revision):
    def git(*args):
        return subprocess.check_output(['git', '-C', str(ROOT), *args])
    commit = git('rev-parse', '--verify', '--end-of-options', revision + '^{commit}').decode().strip()
    files = {name: git('show', f'{commit}:{name}') for name in FILES}
    if b'from widget_status import' in files['host/tracker_fields.py']:
        files['host/widget_status.py'] = git('show', f'{commit}:host/widget_status.py')
    if b'from station_clock import' in files['host/station_page.py']:
        for name in ('host/station_clock.py', 'host/rtc/commission.sh'):
            files[name] = git('show', f'{commit}:{name}')
        digest = hashlib.sha256(files['host/rtc/commission.sh']).hexdigest()
        if digest != 'b3f8376d7da715c6fc399e2367caf5ac43da63d8ba2afea8cff31ba31c116e8a':
            raise ValueError('Unexpected MAX WF clock worker digest')
        hook = 'receiver/S99y-ascent-rtc'
        files[hook] = git('show', f'{commit}:{hook}')
        if hashlib.sha256(files[hook]).hexdigest() != 'ee7851f3997c1e868ff8ba7e942d293e438c3289b1c7853a1d36ada0fba4f753':
            raise ValueError('Unexpected MAX WF clock startup hook digest')
    assets = git('ls-tree', '-r', '--name-only', commit, 'host/station_assets').decode().splitlines()
    for name in assets:
        if name != 'host/station_assets/ascent-control-plus.png':
            raise ValueError(f'Unexpected settings asset: {name}')
        files[name] = git('show', f'{commit}:{name}')
    files['source.commit'] = (commit + '\n').encode()
    for name, expected in WHEELS.items():
        blob = (wheels / name).read_bytes()
        if hashlib.sha256(blob).hexdigest() != expected:
            raise ValueError(f'Unexpected hash for {name}')
        files['wheels/' + name] = blob
    files['SHA256SUMS'] = ''.join(f'{hashlib.sha256(data).hexdigest()}  {name}\n'
                                  for name, data in files.items()).encode()
    with output.open('xb') as raw:
        with gzip.GzipFile(fileobj=raw, filename='', mode='wb', mtime=0) as packed:
            with tarfile.open(fileobj=packed, mode='w') as tar:
                for name, data in files.items():
                    entry = tarfile.TarInfo(name)
                    entry.mode = 0o700 if name.startswith('receiver/') else 0o600
                    entry.size = len(data)
                    tar.addfile(entry, io.BytesIO(data))


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('output', type=Path)
    cli.add_argument('--wheels', required=True, type=Path)
    cli.add_argument('--revision', default='HEAD')
    args = cli.parse_args()
    build(args.output, args.wheels, args.revision)
