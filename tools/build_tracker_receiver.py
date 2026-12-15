"""Build Tracker's standalone Linux AArch64 receiver executable."""
import argparse
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from build_tracker_widget import git


def build(output, revision, compiler):
    commit = git('rev-parse', '--verify', '--end-of-options', revision + '^{commit}').decode().strip()
    with TemporaryDirectory() as directory:
        root = Path(directory)
        for name in ('tracker_ingress.c', 'ascent_ring.c', 'ascent_ring.h',
                     'ascent_sys.h', 'ascent_types.h'):
            (root / name).write_bytes(git('show', f'{commit}:receiver/{name}'))
        binary = root / 'tracker-ingress'
        subprocess.run([compiler, '-std=c11', '-Wall', '-Wextra', '-Werror',
                        '-D_DEFAULT_SOURCE', '-DASCENT_HOSTED', '-O2', '-static',
                        str(root / 'tracker_ingress.c'), str(root / 'ascent_ring.c'),
                        '-o', str(binary)], check=True)
        with output.open('xb') as handle:
            handle.write(binary.read_bytes())
    output.chmod(0o755)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--revision', default='HEAD')
    parser.add_argument('--compiler', default='aarch64-linux-gnu-gcc')
    args = parser.parse_args()
    build(args.output, args.revision, args.compiler)
