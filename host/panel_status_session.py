"""One requested C01 session after an approved stock display handoff.

The caller owns the lifecycle decision. No boot hook, installation, flashing,
or automatic retry. Only a coordinator can coexist with a UART-free Tracker.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

RUNTIME = Path('/tmp/ascent-panel')
UART = Path('/dev/ttyS0')
LOCK = Path('/tmp/esp/lock')
STOCK = Path('/ar8030soc/GlassesUI')
STAGE = Path('/ar8030soc/fw')
PROC = Path('/proc')
TRACKER = Path('/usrdata/ascent/widgets/tracker')
INIT = Path('/etc/init.d')
TRACKER_RUNTIME = Path('/tmp/ascent-tracker')
ABSENT = (
    TRACKER, Path('/etc/init.d/S99ztracker'), Path('/etc/init.d/S99ztracker-settings'),
    Path('/etc/init.d/.acplus-tracker-paused'), Path('/tmp/ascent-tracker/bridge.pid'),
    Path('/tmp/ascent-tracker/settings.pid'), Path('/tmp/ascent-tracker/panel-station.sock'),
    Path('/tmp/ascent-tracker/panel-reply.sock'),
)


def _station_pid(name, script):
    path = TRACKER_RUNTIME / name
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 1 <= info.st_size <= 12:
        return None
    pid = path.read_bytes().strip()
    if not pid.isdigit() or pid.startswith(b'0'):
        return None
    proc = PROC / pid.decode('ascii')
    if ((proc / 'exe').resolve(strict=True) != TRACKER / 'python/bin/python3.11'
            or (proc / 'cmdline').read_bytes().split(b'\0')[1:2] != [os.fsencode(script)]):
        return None
    return pid


def _uart_free_station():
    """Check live roles under the install guard, independent of package version."""
    run = TRACKER_RUNTIME
    settings = TRACKER / 'station-settings/current'
    state = run.lstat()
    if (TRACKER.resolve(strict=True) != TRACKER or not stat.S_ISDIR(state.st_mode)
            or state.st_uid != os.geteuid() or state.st_mode & 0o077
            or not (TRACKER.parent / '.tracker-install.lock').is_file()
            or not settings.resolve(strict=True).is_relative_to(TRACKER / 'station-settings')
            or (INIT / 'S99ztracker-settings').readlink() != settings / 'receiver/S99ztracker-settings'
            or not (INIT / 'S99ztracker-settings').is_file()
            or not _station_pid('settings.pid', settings / 'host/station_supervisor.py')
            or not stat.S_ISSOCK((run / 'panel-station.sock').lstat().st_mode)
            or os.path.lexists(run / 'panel-reply.sock')):
        return False
    active = INIT / 'S99ztracker'
    paused = INIT / '.acplus-tracker-paused'
    running = os.path.lexists(active)
    hook = active if running else paused
    if (running == os.path.lexists(paused) or not hook.is_file()
            or hook.readlink() != TRACKER / 'S99ztracker'):
        return False
    if subprocess.run(['pidof', 'esp_upgrade'], stdout=subprocess.DEVNULL).returncode != 1:
        return False
    ingress = subprocess.run(['pidof', 'tracker-ingress'], stdout=subprocess.PIPE)
    if not running:
        return ingress.returncode == 1 and not os.path.lexists(run / 'bridge.pid')
    bridge = _station_pid('bridge.pid', TRACKER / 'host/receiver_ingress.py')
    child = ingress.stdout.strip()
    if not bridge or ingress.returncode or not child.isdigit() or child.startswith(b'0'):
        return False
    proc = PROC / child.decode('ascii')
    exe = TRACKER / 'tracker-ingress'
    return ((proc / 'exe').resolve(strict=True) == exe
            and (proc / 'cmdline').read_bytes() == os.fsencode(exe) + b'\0--no-panel\0'
            and [line.split() for line in (proc / 'status').read_bytes().splitlines()
                 if line.startswith(b'PPid:')] == [[b'PPid:', bridge]])


def available(*, coordinator=False):
    for parent in (TRACKER.parent, TRACKER.parent.parent):
        try:
            directory = parent.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(directory.st_mode):
            return False
    for item in (TRACKER.parent / '.tracker-retired', TRACKER.parent / '.tracker-package-retired'):
        try:
            item.lstat()
        except FileNotFoundError:
            continue
        return False
    if STAGE.resolve(strict=True) != STAGE or any(p.name.startswith('esp_fw_') and
                                                 p.name.endswith('.bin') for p in STAGE.iterdir()):
        return False
    if coordinator:
        if os.path.lexists(RUNTIME / 'after-unload'):
            return False
        if os.path.lexists(TRACKER):
            try:
                return _uart_free_station()
            except (OSError, RuntimeError):
                return False
    for item in ABSENT:
        try:
            item.lstat()
        except FileNotFoundError:
            continue
        return False
    return subprocess.run(['pidof', 'tracker-ingress', 'esp_upgrade'],
                          stdout=subprocess.DEVNULL).returncode == 1


def owners():
    """Count descriptors, including duplicates and other paths to the same device."""
    target = UART.stat()
    if not stat.S_ISCHR(target.st_mode) or UART.is_symlink():
        raise RuntimeError('Panel device changed')
    result = []
    for proc in PROC.iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            for fd in (proc / 'fd').iterdir():
                try:
                    info = fd.stat()
                    if stat.S_ISCHR(info.st_mode) and info.st_rdev == target.st_rdev:
                        result.append((int(proc.name), (proc / 'exe').resolve(strict=True)))
                except (FileNotFoundError, ProcessLookupError):
                    continue
        except (FileNotFoundError, ProcessLookupError):
            continue
    return result


def stock_owner():
    current = owners()
    if len(current) != 1 or current[0][1] != STOCK or STOCK.resolve(strict=True) != STOCK:
        raise RuntimeError('Stock display ownership unconfirmed')
    if not (PROC / str(current[0][0]) / 'exe').samefile(STOCK):
        raise RuntimeError('Stock display executable changed')
    return current


def wait_for(predicate, seconds):
    end = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= end:
            raise RuntimeError('Panel handoff timed out')
        time.sleep(.05)


@contextmanager
def installation_guard():
    """Exclude a Tracker writer until the serial lease is visible to idle()."""
    import fcntl
    path = TRACKER.parent / '.tracker-install.lock'
    try:
        info = path.lstat()
    except FileNotFoundError:
        # A fresh panel may predate Tracker. Never create its install files.
        yield
        if os.path.lexists(path):
            raise RuntimeError('Tracker installation appeared')
        return
    if not stat.S_ISREG(info.st_mode) or path.resolve(strict=True) != path:
        raise RuntimeError('Tracker installation lock invalid')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if not os.path.samestat(info, os.fstat(fd)):
            raise RuntimeError('Tracker installation lock replaced')
        yield
        if not os.path.samestat(info, path.lstat()):
            raise RuntimeError('Tracker installation lock replaced')
    finally:
        os.close(fd)


@contextmanager
def lease(enabled, *, coordinator=False):
    if type(coordinator) is not bool:
        raise ValueError('Invalid panel lease mode')
    if not enabled() or LOCK.parent.resolve(strict=True) != LOCK.parent:
        raise RuntimeError('Panel unavailable')
    descriptor = None
    written = 0
    requested = complete = False

    def handback_requested():
        # The read-only status probe never takes this lock. A confirmed
        # Tracker transaction keeps it until the stock owner is back.
        import fcntl
        nonlocal requested
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            requested = True
            return True
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return False

    def retained():
        return os.path.samestat(os.fstat(descriptor), LOCK.lstat()) and LOCK.read_bytes() == marker

    try:
        with installation_guard():
            if not available(coordinator=coordinator):
                raise RuntimeError('Panel unavailable')
            original = stock_owner()
            role = 'panel-service-v1' if coordinator else 'panel-status-v1'
            marker = f'{role}:{os.getpid()}:{original[0][0]}\n'.encode()
            descriptor = os.open(LOCK, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            written = os.write(descriptor, marker)
            if written != len(marker):
                raise RuntimeError('Panel lease incomplete')
        wait_for(lambda: not owners(), 5)
        if not retained() or not enabled() or not available(coordinator=coordinator):
            raise RuntimeError('Panel state changed')
        yield retained, handback_requested
        complete = True
    finally:
        if descriptor is not None:
            try:
                if not os.path.samestat(os.fstat(descriptor), LOCK.lstat()):
                    raise RuntimeError('Panel lease changed')
                if LOCK.read_bytes() != marker[:written]:
                    raise RuntimeError('Panel lease changed')
                LOCK.unlink()
                wait_for(lambda: owners() == original, 6)
                if stock_owner() != original or os.path.lexists(LOCK):
                    raise RuntimeError('Stock display handback unconfirmed')
                if complete and requested:
                    # Only the caller holding this exact unlinked inode can
                    # observe the response. No reusable signal file remains.
                    ack = b'stock-returned\n'
                    if os.write(descriptor, ack) != len(ack):
                        raise RuntimeError('Panel acknowledgement incomplete')
            finally:
                os.close(descriptor)


@contextmanager
def child(command, **kwargs):
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, **kwargs)
    try:
        yield proc
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=.6)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise RuntimeError('Panel process did not exit cleanly')


def worker_command():
    return [sys.executable, '-IBS', str(Path(__file__).resolve())]


def after_unload(enabled, binary, *, verify=None):
    """Wait for one explicit Tracker unload during an approved C01 session.

    The caller supplies a live authorization check. A stopped caller leaves
    no queued request. Never infer an unload from a temporarily absent tree.
    """
    import fcntl

    if not enabled():
        return
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    info = RUNTIME.lstat()
    if (not stat.S_ISDIR(info.st_mode) or RUNTIME.resolve(strict=True) != RUNTIME
            or info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise RuntimeError('Unsafe panel runtime directory')
    boot = (PROC / 'sys/kernel/random/boot_id').read_text().strip()
    path = RUNTIME / 'after-unload'
    marker = f'panel-wait-v1:{boot}:{os.getpid()}\n'.encode()
    with path.open('xb', buffering=0) as handle:
        def retained():
            try:
                return os.path.samestat(os.fstat(handle.fileno()), path.lstat())
            except FileNotFoundError:
                return False

        def requested():
            if not retained() or path.read_bytes() != marker:
                raise RuntimeError('Panel request replaced')
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
            return False

        def ready():
            if not enabled() or not requested():
                raise RuntimeError('Panel request expired')
            path.unlink()
            ack = b'panel-active\n'
            if handle.write(ack) != len(ack):
                raise RuntimeError('Panel acknowledgement incomplete')

        try:
            if handle.write(marker) != len(marker):
                raise RuntimeError('Panel request incomplete')
            while enabled():
                if requested():
                    if not available():
                        raise RuntimeError('Tracker removal unconfirmed')
                    # Stock may still be reclaiming the serial port.
                    wait_for(lambda: bool(owners()) or not enabled() or not requested(), 6)
                    if not enabled() or not requested():
                        return
                    if verify is None:
                        return run(enabled, binary, ready=ready)
                    return run(enabled, binary, ready=ready, verify=verify)
                time.sleep(.1)
        finally:
            if retained():
                path.unlink()


def run(enabled, binary, *, ready=None, verify=None):
    """A verified caller keeps enabled true only for this boot and C01 session."""
    import termios
    with lease(enabled) as (retained, handback_requested):
        for name in ('panel-station.sock', 'panel-reply.sock'):
            if os.path.lexists(RUNTIME / name):
                raise RuntimeError('Panel socket already present')
        with child(worker_command()) as worker:
            def worker_ready():
                if worker.poll() is not None:
                    raise RuntimeError('Panel worker failed')
                return (RUNTIME / 'panel-station.sock').is_socket()
            wait_for(worker_ready, 3)
            if owners() or not retained() or not enabled() or not available():
                raise RuntimeError('Panel handoff changed')
            fd = os.open(UART, os.O_RDWR | os.O_NOCTTY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                saved = termios.tcgetattr(fd)
                try:
                    if verify is not None:
                        verify(fd)
                        if not retained() or not enabled() or not available():
                            raise RuntimeError('Panel authorization changed')
                    with child([binary, str(fd)], pass_fds=(fd,)) as bridge:
                        os.close(fd)
                        fd = None
                        expected = [(bridge.pid, Path(binary).resolve(strict=True))]
                        handed_back = False
                        while enabled():
                            if bridge.poll() is not None or worker.poll() is not None:
                                raise RuntimeError('Panel provider stopped')
                            if not retained() or owners() != expected or not available():
                                raise RuntimeError('Panel ownership changed')
                            if ready is not None and (RUNTIME / 'panel-reply.sock').is_socket():
                                ready()
                                ready = None
                            if handback_requested():
                                handed_back = True
                                break
                            time.sleep(.25)
                    if bridge.returncode:
                        raise RuntimeError('Panel bridge stopped unexpectedly')
                    return handed_back
                finally:
                    if fd is not None:
                        termios.tcsetattr(fd, termios.TCSANOW, saved)
                    elif retained() and not owners():
                        check = os.open(UART, os.O_RDWR | os.O_NOCTTY | os.O_NOFOLLOW | os.O_NONBLOCK)
                        try:
                            if termios.tcgetattr(check) != saved:
                                termios.tcsetattr(check, termios.TCSANOW, saved)
                        finally:
                            os.close(check)
            finally:
                if fd is not None:
                    os.close(fd)


def _check_image(fd, factory, digest):
    """Read only the build receipt over the exclusive descriptor before transfer."""
    import select
    import termios
    import tty

    def packet(op, data):
        return (bytes((254, 239, op, 0, len(data))) + data +
                sum(data).to_bytes(2, 'big') + b'\r\n')

    tty.setraw(fd, termios.TCSANOW)
    attrs = termios.tcgetattr(fd)
    attrs[4] = attrs[5] = termios.B115200
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    nonce = os.urandom(4)
    if not any(nonce):
        raise RuntimeError('Missing receipt nonce')
    request = packet(0xf6, nonce)
    expected = packet(0x76, bytes((1, 1, int(factory[-1]))) + nonce + digest)
    if os.write(fd, request) != len(request):
        raise RuntimeError('Incomplete panel query')
    deadline = time.monotonic() + 2
    buf = b''
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            raise RuntimeError('Panel build unconfirmed')
        chunk = os.read(fd, 512)
        if not chunk:
            raise RuntimeError('Panel disconnected')
        buf += chunk
        if expected in buf:
            return
        # Skip unrelated status polls and retain any split receipt prefix.
        buf = buf[-(len(expected) - 1):]


def supervise(approval, binary, *, start_now):
    """Run one boot's approved C01 session. Only a deliberate handback rearms.

    The trusted caller supplies (receiver boot, factory version, application
    SHA-256) while the same reviewed receiver and C01 selection remain active.
    Supplying None revokes the session. A failed inspection or bridge exits
    instead of repeatedly trying to reclaim the port.
    """
    import re
    approved = approval()
    if approved is None:
        return
    if type(start_now) is not bool or type(approved) is not tuple or len(approved) != 3:
        raise ValueError('Invalid display approval')
    boot, factory, digest = approved
    if (type(boot) is not str or not re.fullmatch('[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', boot)
            or boot == '00000000-0000-0000-0000-000000000000'
            or factory not in ('1.18.4', '1.18.5') or type(digest) is not str
            or not re.fullmatch('[a-f0-9]{64}', digest) or digest == '0' * 64):
        raise ValueError('Invalid display approval')
    boot_path = PROC / 'sys/kernel/random/boot_id'

    def enabled():
        return boot_path.read_text().strip() == boot and approval() == approved

    owner = [(os.getpid(), Path(sys.executable).resolve())]

    def verify(fd):
        if owners() != owner or not enabled():
            raise RuntimeError('Display inspection owner changed')
        _check_image(fd, factory, bytes.fromhex(digest))
        if owners() != owner or not enabled():
            raise RuntimeError('Display inspection owner changed')

    if not enabled():
        return
    if start_now and not run(enabled, binary, verify=verify):
        return
    while enabled():
        if not after_unload(enabled, binary, verify=verify):
            return


if __name__ == '__main__':
    # Only the worker starts in the child. No command line starts a lease.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import panel_station
    panel_station.RUNTIME = RUNTIME
    import select
    panel_station.serve(panel_only=True, active=lambda: not select.select([0], [], [], 0)[0])
