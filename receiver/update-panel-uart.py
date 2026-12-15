"""Install the two-way panel UART adapter on the supported Tracker receiver."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time

from station_msl import ROOT, RUNTIME, HOOK, runtime_state

HERE = Path(__file__).resolve().parent
ORIGINAL = {
    'tracker-ingress': 'fd6e93e0a61098ec9fb6280440857b454592c0f8673960097efc6afa2542e9b9',
    'host/receiver_ingress.py': '38fb568910af951708a29079794cad0c6f362ba960dd791f655c3ac08a51da9e',
}
BACKUP = '.panel-uart-original-51db9ba'
LABEL_ONLY = '46df301caff0f58a2fc54c54f1f7e73d86b2d356ca95a16b5eeaf57f85c41855'
HOST = 'host/receiver_ingress.py'
# d81a3e7 already runs the two-way station bridge. Keep its earlier
# rollback transaction independent from the pairing and recovery update.
STATION_BRIDGE = 'fc18f8f5958379d7f3bd3641b4fa101afa068d80d7040088749775325e6a3d13'


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def sha(path):
    require(path.resolve() == path and stat.S_ISREG(path.lstat().st_mode) and
            path.stat().st_size < 3000000, 'unexpected file at ' + path.name)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace(source, destination):
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(source.read_bytes())
            os.fchmod(stream.fileno(), stat.S_IMODE(source.stat().st_mode))
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, destination)
            sync_dir(destination.parent)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def lifecycle():
    # The existing start/stop hook takes this lock itself.
    with (RUNTIME / 'lifecycle.lock').open('a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        yield


def change_service(action):
    if action == 'start':
        require(not any(Path('/ar8030soc/fw').glob('esp_fw_*_*_*.bin')), 'panel updater still staged')
    subprocess.run([str(HOOK), action], check=True, timeout=12,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


def healthy(current):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if runtime_state()[0]:
            expected = os.O_RDWR if current else os.O_WRONLY
            for proc in Path('/proc').glob('[0-9]*'):
                try:
                    if (proc / 'exe').resolve(strict=True) != ROOT / 'tracker-ingress':
                        continue
                    for fd in (proc / 'fd').iterdir():
                        if os.readlink(fd) != '/dev/ttyS0':
                            continue
                        lines = (proc / 'fdinfo' / fd.name).read_text().splitlines()
                        if any(line.startswith('flags:') and
                               int(line.split()[1], 8) & os.O_ACCMODE == expected for line in lines):
                            if not current or (RUNTIME / 'panel-reply.sock').is_socket():
                                return
                except (FileNotFoundError, ProcessLookupError):
                    continue
        time.sleep(.2)
    raise ValueError('running UART ownership unconfirmed')


def install(action):
    require(action in ('inspect', 'apply-stopped', 'start', 'rollback'), 'unknown action')
    require(os.geteuid() == 0 and os.uname().machine == 'aarch64' and ROOT.resolve() == ROOT
            and HOOK.is_symlink() and HOOK.resolve() == ROOT / 'S99ztracker', 'receiver layout differs')
    manifest = json.loads((HERE / 'manifest.json').read_text())
    target = manifest['files']
    require(set(target) == set(ORIGINAL), 'invalid payload set')
    for name, digest in target.items():
        require(sha(HERE / 'payload' / name) == digest, 'unexpected payload digest')
    for name, digest in manifest['required'].items():
        require(sha(ROOT / name) == digest, 'unexpected installed ' + name)
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    require(RUNTIME.resolve() == RUNTIME, 'unexpected runtime path')
    directory = os.open(ROOT, os.O_DIRECTORY)
    try:
        # AC+ and the local settings backend lock the receiver directory when they change MSL.
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        baselines = {'base': ORIGINAL, 'label-only': {**ORIGINAL, HOST: LABEL_ONLY}}
        hashes = {n: sha(ROOT / n) for n in ORIGINAL}
        station_base = {'tracker-ingress': STATION_BRIDGE, HOST: LABEL_ONLY}
        station_marker = ROOT / '.panel-readback-rollback.json'
        station_upgrade = hashes == station_base or (hashes == target and station_marker.exists())
        if station_upgrade:
            baselines = {'station': station_base}
        require(all(hashes[n] in ({base[n] for base in baselines.values()} | {target[n]}) for n in ORIGINAL),
                'unexpected installed file digest')
        known_base = next((name for name, pins in baselines.items() if hashes == pins), None)
        state = 'current' if hashes == target else known_base or 'mixed'
        was_running = runtime_state()[0]
        # Older kits used one fixed backup. New transactions retain distinct
        # snapshots so reinstalling after a label-only update preserves that update.
        marker = station_marker if station_upgrade else ROOT / '.panel-uart-rollback.json'
        require(marker.resolve() == marker, 'unexpected transaction record')
        record = None
        if marker.exists():
            require(marker.is_file() and marker.stat().st_size <= 512, 'invalid transaction record')
            record = json.loads(marker.read_text())
            require(isinstance(record, dict) and record.get('base') in baselines and
                    record.get('phase') in ('active', 'restored') and
                    isinstance(record.get('directory'), str) and
                    Path(record['directory']).name == record['directory'] and
                    (record['directory'] == BACKUP or record['directory'].startswith('.panel-uart-backup-')),
                    'invalid transaction record')
        elif not station_upgrade and (ROOT / BACKUP).exists():
            record = dict(base='base', directory=BACKUP, phase='active')
        # A completed rollback permits a fresh snapshot of either accepted
        # baseline and its current service state. A mixed install must use the
        # same original record even after a power interruption.
        new_run = action == 'apply-stopped' and known_base and (
            not record or record['phase'] == 'restored' or
            record['base'] != known_base)
        if record and not new_run:
            backup = ROOT / record['directory']
            baseline = baselines[record['base']]
            require(backup.resolve() == backup and backup.is_dir() and
                    all(sha(backup / Path(n).name) == h for n, h in baseline.items()), 'backup digest differs')
            first_running = (backup / 'running').read_text().strip()
            require(first_running in ('0', '1'), 'backup metadata invalid')
        else:
            require(known_base is not None, 'verified backup missing')
            backup = None
            baseline = baselines[known_base]
            first_running = '1' if was_running else '0'
        if action == 'inspect':
            return dict(code_state=state, running=was_running, originals_saved=backup is not None)

        def record_phase(phase):
            record['phase'] = phase
            with tempfile.NamedTemporaryFile(dir=ROOT, delete=False) as out:
                temp = Path(out.name)
                try:
                    out.write(json.dumps(record).encode())
                    out.flush()
                    os.fsync(out.fileno())
                    os.replace(temp, marker)
                    sync_dir(ROOT)
                finally:
                    temp.unlink(missing_ok=True)

        if action == 'start':
            require(state == 'current', 'updated code required')
            if not was_running:
                change_service('start')
            healthy(True)
            return dict(code_state=state, running=True, uart='read-write')

        if action == 'rollback':
            require(backup is not None, 'no original backup')
            require(known_base is None or known_base == record['base'], 'different baseline already installed')
        elif backup is None:
            backup = Path(tempfile.mkdtemp(prefix='.panel-uart-backup-', dir=ROOT))
            try:
                for name, digest in baseline.items():
                    saved = backup / Path(name).name
                    replace(ROOT / name, saved)
                    require(sha(saved) == digest, 'installed file changed during backup')
                with (backup / 'running').open('x') as f:
                    f.write(first_running + '\n')
                    f.flush()
                    os.fsync(f.fileno())
                sync_dir(backup)
            except Exception:
                shutil.rmtree(backup)
                raise
            record = dict(base=known_base, directory=backup.name)
            record_phase('active')

        def restore_files():
            with lifecycle():
                require(not runtime_state()[0], 'Tracker running during rollback')
                for name in reversed(tuple(baseline)):
                    if sha(ROOT / name) != baseline[name]:
                        replace(backup / Path(name).name, ROOT / name)
                require(all(sha(ROOT / n) == h for n, h in baseline.items()), 'rollback digest differs')

        if was_running:
            change_service('stop')
        if action == 'rollback':
            restore_files()
            if first_running == '1':
                change_service('start')
                healthy(record['base'] == 'station')
            record_phase('restored')
            return dict(code_state=record['base'], running=runtime_state()[0], originals_saved=True)

        try:
            with lifecycle():
                require(not runtime_state()[0], 'Tracker running during installation')
                for name in ORIGINAL:
                    if sha(ROOT / name) != target[name]:
                        replace(HERE / 'payload' / name, ROOT / name)
                require(all(sha(ROOT / n) == h for n, h in target.items()), 'installed digest differs')
        except Exception:
            restore_files()
            if was_running:
                change_service('start')
                healthy(record['base'] == 'station')
            record_phase('restored')
            raise
        return dict(code_state='current', running=False, originals_saved=True)
    finally:
        os.close(directory)


if __name__ == '__main__':
    try:
        print(json.dumps(install(sys.argv[1])))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
