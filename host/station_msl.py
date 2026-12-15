"""Receiver-local access to the station MSL used by the installed MAX Tracker."""
import hashlib
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time


ROOT = Path('/usrdata/ascent/widgets/tracker')
RUNTIME = Path('/tmp/ascent-tracker')
HOOK = Path('/etc/init.d/S99ztracker')
PROC = Path('/proc')


class Failure(Exception):
    """A station setting could not be read, applied or verified."""


def require(condition, code):
    if not condition:
        raise Failure(code)


def valid_elevation(value):
    return type(value) in (int, float) and abs(value) <= 100000 and math.isfinite(value)


def parse_config(raw):
    if raw is None:
        return None, None, False
    try:
        parts = raw.decode('ascii').split()
        if (len(raw.splitlines()) != 1 or len(parts) not in (2, 3)
                or (len(parts) == 3 and parts[2] != 'crsf-msl')):
            raise ValueError
        home, geoid = float(parts[0]), parts[1]
        if not valid_elevation(home) or (geoid != 'egm96' and not valid_elevation(float(geoid))):
            raise ValueError
        return home, geoid, len(parts) == 3
    except (ValueError, OverflowError):
        raise Failure('TRACKER_HOME_CONFIG_INVALID') from None


def read_config():
    path = ROOT / 'position.conf'
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    require(stat.S_ISREG(info.st_mode) and info.st_size <= 256, 'TRACKER_HOME_CONFIG_INVALID')
    raw = path.read_bytes()
    parse_config(raw)
    return raw


def replace_config(raw):
    path = ROOT / 'position.conf'
    if raw is None:
        path.unlink(missing_ok=True)
    else:
        with tempfile.NamedTemporaryFile(dir=ROOT, delete=False) as out:
            temp = Path(out.name)
            try:
                out.write(raw)
                out.flush()
                os.fsync(out.fileno())
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
    fd = os.open(ROOT, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def argv_for(pid):
    proc = PROC / pid
    try:
        exe = (proc / 'exe').resolve(strict=True)
        argv = (proc / 'cmdline').read_bytes().split(b'\0')
    except FileNotFoundError:
        return None
    if (exe == (ROOT / 'python/bin/python3.11').resolve()
            and argv[1:2] == [os.fsencode(ROOT / 'host/receiver_ingress.py')]):
        return argv
    return None


def runtime_state():
    pidfile = RUNTIME / 'bridge.pid'
    require(not pidfile.is_symlink(), 'TRACKER_HOME_STATE_UNVERIFIED')
    try:
        pid = pidfile.read_text().strip()
    except FileNotFoundError:
        pid = None
    if pid is not None:
        require(re.fullmatch('[1-9][0-9]{0,7}', pid), 'TRACKER_HOME_STATE_UNVERIFIED')
        argv = argv_for(pid)
        if argv is not None:
            options = argv[:argv.index(b'--')] if b'--' in argv else argv
            if b'--home-msl' not in options:
                return True, None
            try:
                home = float(options[options.index(b'--home-msl') + 1])
            except (IndexError, ValueError):
                raise Failure('TRACKER_HOME_STATE_UNVERIFIED') from None
            require(options.count(b'--home-msl') == 1 and valid_elevation(home), 'TRACKER_HOME_STATE_UNVERIFIED')
            return True, home
        require(not (PROC / pid).exists(), 'TRACKER_HOME_STATE_UNVERIFIED')
    # Starting a second copy while an unrecorded bridge owns the UART is unsafe.
    for process in PROC.glob('[0-9]*'):
        require(argv_for(process.name) is None, 'TRACKER_HOME_STATE_UNVERIFIED')
    return False, None


def grid_ready():
    grid = ROOT / 'data/egm96_15.gtx'
    return (grid.is_file() and grid.resolve() == grid and grid.stat().st_size == 4153000
            and (ROOT / 'host/egm96_grid.py').is_file()
            and hashlib.sha256(grid.read_bytes()).hexdigest() ==
            'c02a6eb70a7a78efebe5adf3ade626eb75390e170bb8b3f36136a2c28f5326a0')


def snapshot(raw, state, boot_id):
    home, _, crsf = parse_config(raw)
    running, active = state
    content = b'absent' if raw is None else b'present\0' + raw
    revision = hashlib.sha256(boot_id + repr(state).encode('ascii') + content).hexdigest()
    return dict(home_msl_m=home, active_home_msl_m=active, running=running,
                crsf_msl=crsf, revision=revision)


def hook(action):
    result = subprocess.run([str(HOOK), action], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=10)
    require(result.returncode == 0, 'TRACKER_HOME_SERVICE_FAILED')


def start(expected):
    hook('start')
    status = RUNTIME / 'status.json'
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        try:
            # The init script clears its old status before spawning the new bridge.
            if (runtime_state() == (True, expected) and not status.is_symlink()
                    and stat.S_ISREG(status.stat().st_mode) and abs(time.time() - status.stat().st_mtime) <= 5):
                return
        except (Failure, FileNotFoundError):
            pass
        time.sleep(.2)
    raise Failure('TRACKER_HOME_SERVICE_FAILED')


def stop():
    hook('stop')
    require(runtime_state() == (False, None), 'TRACKER_HOME_SERVICE_FAILED')


def restore(raw, original_state):
    now = runtime_state()
    if read_config() != raw:
        if now[0]:
            stop()
        replace_config(raw)
    if original_state[0] and not runtime_state()[0]:
        start(parse_config(raw)[0])
    require(read_config() == raw and runtime_state() == original_state, 'TRACKER_HOME_ROLLBACK_UNCONFIRMED')


def transaction(value, revision, boot_id):
    raw = read_config()
    state = runtime_state()
    before = snapshot(raw, state, boot_id)
    if revision is None:
        return before
    require(revision == before['revision'], 'TRACKER_HOME_CHANGED')
    require(valid_elevation(value), 'TRACKER_HOME_INVALID')
    value = float(value)
    previous, geoid, crsf = parse_config(raw)
    running, active = state
    if previous == value and (not running or active == value):
        return before
    if geoid is None:
        require(grid_ready(), 'TRACKER_HOME_GEOID_REQUIRED')
        geoid = 'egm96'
    # Mirror AC+'s one-line position.conf. A runtime-only mismatch needs a restart
    # but no flash write when the intended bytes are already saved.
    new = raw if previous == value else (f'{value!r} {geoid}' + (' crsf-msl' if crsf else '') + '\n').encode('ascii')
    try:
        if running:
            stop()
        if new != raw:
            replace_config(new)
        if running:
            start(value)
        observed = read_config()
        after = runtime_state()
        require(observed == new and after == (running, value if running else None), 'TRACKER_HOME_APPLY_FAILED')
        return snapshot(observed, after, boot_id)
    except (OSError, Failure, subprocess.SubprocessError):
        try:
            restore(raw, state)
        except (OSError, Failure, subprocess.SubprocessError):
            raise Failure('TRACKER_HOME_ROLLBACK_UNCONFIRMED') from None
        raise Failure('TRACKER_HOME_PREVIOUS_RESTORED') from None


def locked(value, revision):
    import fcntl
    require(ROOT.is_dir() and ROOT.resolve() == ROOT and HOOK.is_symlink()
            and HOOK.resolve() == ROOT / 'S99ztracker' and os.access(HOOK, os.X_OK)
            and (ROOT / 'python/bin/python3.11').is_file() and (ROOT / 'host/receiver_ingress.py').is_file(),
            'TRACKER_HOME_NOT_INSTALLED')
    require(not RUNTIME.is_symlink(), 'TRACKER_HOME_STATE_UNVERIFIED')
    fd = os.open(ROOT, os.O_DIRECTORY)
    try:
        # AC+ locks the Tracker directory inode during its SSH transaction.
        mode = fcntl.LOCK_SH if revision is None else fcntl.LOCK_EX
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failure('TRACKER_HOME_BUSY') from None
        boot_id = (PROC / 'sys/kernel/random/boot_id').read_bytes().strip()
        require(re.fullmatch(rb'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', boot_id), 'TRACKER_HOME_STATE_UNVERIFIED')
        return transaction(value, revision, boot_id)
    finally:
        os.close(fd)


def read_station():
    try:
        return locked(None, None)
    except OSError:
        raise Failure('TRACKER_HOME_STATE_UNVERIFIED') from None


def save_station(value, revision):
    require(isinstance(revision, str) and re.fullmatch('[0-9a-f]{64}', revision)
            and valid_elevation(value), 'TRACKER_HOME_INVALID')
    try:
        return locked(value, revision)
    except OSError:
        raise Failure('TRACKER_HOME_STATE_UNVERIFIED') from None
