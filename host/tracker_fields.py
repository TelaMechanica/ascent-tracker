"""Local Tracker fields for the independent front panel service.

Only station elevation and source-feed liveness are requestable. Actual
source snapshots are sent separately by tracker-ingress.
"""
from collections import OrderedDict
import fcntl
import math
import os
from pathlib import Path
import signal
import socket
import stat
import struct
import zlib

# Little-endian, like the ESP32-S3. The revision is the opaque, full SHA-256
# from the same configuration transaction used by the Wi-Fi settings page.
BODY = struct.Struct('<4sBQd32s')
CHECK = struct.Struct('<I')
SIZE = BODY.size + CHECK.size
MAGIC = b'MSL1'
GET, SET, UNSET, STORED, SAVED, FAILED, CHANGED, REPORT, REPORTING, WAITING = range(1, 11)
RUNTIME = Path('/tmp/ascent-tracker')
PANEL_PEER = Path('/tmp/ascent-panel/tracker.sock')


def message(kind, sequence, value=0., revision=bytes(32)):
    body = BODY.pack(MAGIC, kind, sequence, value, revision)
    return body + CHECK.pack(zlib.crc32(body))


def unpack(data):
    if len(data) != SIZE or zlib.crc32(data[:-4]) != CHECK.unpack(data[-4:])[0]:
        return None
    magic, kind, sequence, value, revision = BODY.unpack(data[:-4])
    if magic != MAGIC or not sequence or not math.isfinite(value) or abs(value) > 100000:
        return None
    return kind, sequence, value, revision


def widget_reporting():
    from station_msl import Failure, runtime_state
    from widget_status import read_status
    # The Tracker boot hook removes the prior status before starting the
    # bridge. Only its live receiver process publishes these snapshots.
    try:
        running, _ = runtime_state()
    except (Failure, OSError):
        return False
    return running and read_status(RUNTIME / 'status.json')['state'] == 'observed'


class TrackerFields:
    def __init__(self, read_station, save_station, reporting=widget_reporting):
        self.read_station = read_station
        self.save_station = save_station
        self.reporting = reporting
        self.replies = OrderedDict()

    def handle(self, data):
        request = unpack(data)
        if request is None:
            return None
        kind, sequence, value, revision = request
        if kind == REPORT:
            if value != 0 or any(revision):
                return None
            return message(REPORTING if self.reporting() else WAITING, sequence)
        if kind not in (GET, SET) or (kind == GET and (value != 0 or any(revision))):
            return None
        # Periodic elevation reads always sample the current station. They
        # must neither replay a past reading nor evict SET acknowledgements.
        if kind == GET:
            try:
                result = self.read_station()
                home = result['home_msl_m']
                if result['running'] and result['active_home_msl_m'] != home:
                    return message(FAILED, sequence)
                return message(UNSET if home is None else STORED, sequence,
                               0 if home is None else home, bytes.fromhex(result['revision']))
            except Exception:
                return message(FAILED, sequence)
        if sequence in self.replies:
            original, reply = self.replies[sequence]
            return reply if original == data else None
        # Don't call the writer twice when its initial reply crossed a service restart.
        try:
            result = self.save_station(value, revision.hex())
            if (result['home_msl_m'] != value or
                    (result['running'] and result['active_home_msl_m'] != value)):
                raise ValueError('station readback differs')
            reply = message(SAVED, sequence, value, bytes.fromhex(result['revision']))
        except Exception as exc:
            reply = message(CHANGED if str(exc) == 'TRACKER_HOME_CHANGED' else FAILED, sequence)
        self.replies[sequence] = data, reply
        if len(self.replies) > 32:
            self.replies.popitem(last=False)
        return reply


def _private_peer():
    try:
        directory = PANEL_PEER.parent.lstat()
        endpoint = PANEL_PEER.lstat()
    except OSError:
        return False
    return (stat.S_ISDIR(directory.st_mode) and stat.S_ISSOCK(endpoint.st_mode)
            and directory.st_uid == endpoint.st_uid == os.geteuid()
            and not ((directory.st_mode | endpoint.st_mode) & 0o077))


def serve():
    from station_msl import read_station, save_station
    settings = TrackerFields(read_station, save_station)
    os.umask(0o077)
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    info = RUNTIME.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise RuntimeError('Tracker runtime directory owner or permissions invalid')
    address = str(RUNTIME / 'panel-station.sock')
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with (RUNTIME / 'panel-station.lock').open('a') as lock, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = Path(address)

        # The station supervisor can restart this worker after a crash.
        if os.path.lexists(path):
            stale = path.lstat()
            if not stat.S_ISSOCK(stale.st_mode) or stale.st_uid != os.geteuid():
                raise RuntimeError('Unexpected station endpoint')
            path.unlink()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        sock.bind(address)
        # Keep the bound inode alive so replacement cannot recycle its ID.
        endpoint = os.open(path, os.O_PATH | os.O_NOFOLLOW)

        def retained():
            try:
                return os.path.samestat(os.fstat(endpoint), path.lstat())
            except FileNotFoundError:
                return False

        try:
            sock.settimeout(.25)
            while not stopping:
                if not retained():
                    raise RuntimeError('Tracker fields socket changed')
                try:
                    data, ancillary, flags, sender = sock.recvmsg(SIZE + 1, socket.CMSG_SPACE(12))
                except socket.timeout:
                    continue

                if sender != str(PANEL_PEER) or flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC):
                    continue
                if not _private_peer() or not any(
                        level == socket.SOL_SOCKET and kind == socket.SCM_CREDENTIALS
                        and len(value) == 12 and struct.unpack('iII', value)[1] == os.geteuid()
                        for level, kind, value in ancillary):
                    continue
                if not retained():
                    raise RuntimeError('Tracker fields socket changed')
                reply = settings.handle(data)
                if reply and _private_peer():
                    try:
                        sock.sendto(reply, socket.MSG_DONTWAIT, sender)
                    except OSError:
                        # The panel service can disappear during an MSL save.
                        pass
        finally:
            try:
                if retained():
                    path.unlink(missing_ok=True)
            finally:
                os.close(endpoint)


if __name__ == '__main__':
    serve()
