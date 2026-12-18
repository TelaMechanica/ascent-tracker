"""Standalone panel reference. Excluded from the Tracker station payload."""
from collections import OrderedDict
import hashlib
import math
import os
from pathlib import Path
import signal
import socket
import stat
import struct
import time
from typing import NamedTuple
import zlib

# Little-endian, like the ESP32-S3. The revision is the opaque, full SHA-256
# from the same configuration transaction used by the Wi-Fi settings page.
BODY = struct.Struct('<4sBQd32s')
CHECK = struct.Struct('<I')
SIZE = BODY.size + CHECK.size
MAGIC = b'MSL1'
GET, SET, UNSET, STORED, SAVED, FAILED, CHANGED, REPORT, REPORTING, WAITING = range(1, 11)
REPORT_WITH_BARS, REPORTING_WITH_BARS = 11, 12
FIELDS, FIELD_LAYOUT = 13, 14
ROWS, ROW_SNAPSHOT = 15, 16
PANEL_ROWS, PANEL_SNAPSHOT = 17, 18
FIELD_LAYOUT_ROWS = 4
DEFAULT_ROWS = bytes((4, 7, 8, 5))
RUNTIME = Path('/tmp/ascent-tracker')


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


# Ground STATUS on receiver loopback. The header is the reviewed fixed
# command 0x01000000 with a two-byte zero request, complement-XOR and footer.
STATUS_REQUEST = bytes.fromhex('aa02000000010000000000000000000000560000bb')


def decode_ground_status(packet):
    if len(packet) != 319:
        return None, None
    header = packet[:18]
    checksum = 0xff
    for byte in header[:17]:
        checksum ^= byte
    if (header[0] != 0xaa or int.from_bytes(header[1:5], 'little') != 300
            or header[5:9] != STATUS_REQUEST[5:9] or any(header[13:17])
            or header[17] != checksum or packet[-1] != 0xbb):
        return None, None
    # meta1 is an opaque tag allocated by Ground. The 300-byte data body
    # identifies the local link state at 252 and the receive MCS at 253.
    state, mcs = packet[18 + 252:18 + 254]
    # Only confirmed idle has a known bar count. Linked quality comes from
    # GlassesUI, which does not own the UART while Tracker is running.
    if state == 0:
        return None, 0
    return (mcs if state == 2 and mcs < 255 else None), None


def _loopback(request):
    # One new loopback connection per sample keeps delayed replies from being
    # attributed to later requests. Bound the entire operation, including
    # fragmented reads, well inside the panel's one-second request window.
    if request not in (STATUS_REQUEST, DEBUG_REQUEST, POWER_SETTING_REQUEST):
        raise ValueError('Unsupported Ground read')
    size = {STATUS_REQUEST: 319, DEBUG_REQUEST: 235, POWER_SETTING_REQUEST: 21}[request]
    deadline = time.monotonic() + 0.3
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        sock.connect(('127.0.0.1', 50000))
        sock.settimeout(max(0., deadline - time.monotonic()))
        sock.sendall(request)
        packet = bytearray()
        while len(packet) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return b''
            sock.settimeout(remaining)
            chunk = sock.recv(size - len(packet))
            if not chunk:
                return b''
            packet.extend(chunk)
        return bytes(packet) if time.monotonic() <= deadline else b''


def read_ground_status():
    return decode_ground_status(_loopback(STATUS_REQUEST))


# Fixed DEBUG read. The station and standalone panel each ship this file
# alone. Keep the second pin and offsets aligned with ascent_rf_qos and
# max_rf_rpc. The Ground executable and the RPC daemon have different hashes.
DEBUG_REQUEST = bytes.fromhex('aa040000000100006b00000000000000003b00000000bb')
GROUND_SHA256 = '313102f1bfdf3be77a90e2b6bb17eacd94431aeb40ccf54cdcf8c349038e0bef'
MAX_19_2_17_GROUND_SHA256 = '3168957c0e259f4fe6ccc68c0752bef431c4a5e79e123252966bf0014ba71db0'
# 19.2.17 Ground GET_CUR_POWER. Its one-byte selector is zero. The two
# tables at 0x32b1e8 and 0x32b260 feed the dBm comparison at 0xa90a4.
# Some hardware profiles subtract two before comparing (0xa9010).
POWER_SETTING_REQUEST = bytes.fromhex('aa010000000100000800000000000000005d00bb')
_TABLE_DBM = frozenset((11, 17, 19, 20, 24, 25, 27, 28, 30, 31, 32, 34, 37))
_GROUND_SETTINGS_DBM = _TABLE_DBM | {value - 2 for value in _TABLE_DBM}


class GroundRF(NamedTuple):
    frequency_mhz: int | None
    ground_tx_power_code: int | None


def _linked_pair():
    packet = _loopback(STATUS_REQUEST)
    if decode_ground_status(packet)[0] is None:
        return None
    local, peer = packet[18 + 6:18 + 10], packet[18 + 254:18 + 258]
    return (local, peer) if any(local) and any(peer) else None


def _ground_identity():
    found = []
    for entry in Path('/proc').glob('[0-9]*/comm'):
        try:
            if entry.read_bytes().strip() == b'ar_ldy_gnd':
                exe = entry.parent / 'exe'
                info = exe.stat()
                found.append((exe, info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return found[0] if len(found) == 1 else None


def _decode_frequency(packet, *, tagged=False):
    if len(packet) != 235:
        return None
    header = packet[:18]
    checksum = 0xff
    for byte in header[:17]:
        checksum ^= byte
    if (header[0] != 0xaa or int.from_bytes(header[1:5], 'little') != 216
            or header[5:9] != DEBUG_REQUEST[5:9] or any(header[13:17])
            or (not tagged and any(header[9:13]))
            or header[17] != checksum or packet[-1] != 0xbb):
        return None
    # Local Ground TX centre at +12 in kHz. Peer (+76) is a different
    # direction. Follow the receiver's integer MHz display conversion.
    mhz = struct.unpack_from('<I', packet, 18 + 12)[0] // 1000
    return mhz if 0 < mhz < 65535 else None


def read_rx_mcs():
    return read_ground_status()[0]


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


# Shared receiver settings are independent of Tracker's install and runtime trees.
PANEL_ROOT = Path('/usrdata/ascent/panel-settings')
FIELD_IDS = ('none', 'tracker.link', 'tracker.sources', 'tracker.forwarding',
             'receiver.mode', 'receiver.mcs', 'tracker.msl', 'receiver.frequency', 'receiver.power')


def _layout_directory(create=False):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(PANEL_ROOT.parent, flags)
    try:
        info = os.fstat(parent)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise PermissionError('Unsafe settings parent')
        if create:
            try:
                os.mkdir(PANEL_ROOT.name, 0o700, dir_fd=parent)
                os.fsync(parent)
            except FileExistsError:
                pass
        directory = os.open(PANEL_ROOT.name, flags, dir_fd=parent)
    finally:
        os.close(parent)
    info = os.fstat(directory)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        os.close(directory)
        raise PermissionError('Unsafe panel settings directory')
    return directory


def save_field_layout(fields):
    """Persist only the line selectors. Actual display requires a fresh panel poll."""
    import secrets
    if (not isinstance(fields, list) or len(fields) not in (3, FIELD_LAYOUT_ROWS)
            or any(f not in (FIELD_IDS[:4] if len(fields) == 3 else FIELD_IDS) for f in fields)):
        raise ValueError('Unsupported panel layout')
    if len(fields) == 3 and not widget_reporting():
        raise RuntimeError('Tracker is unavailable')
    data = bytes(FIELD_IDS.index(f) for f in fields)
    name = '.fields-' + secrets.token_hex(12)
    directory = _layout_directory(create=True)
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, 'wb') as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, 'panel-fields', src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            try:
                os.unlink(name, dir_fd=directory)
            except FileNotFoundError:
                pass
    finally:
        os.close(directory)
    if read_field_layout() != data:
        raise RuntimeError('Layout changed during save')
    return {'persistent': True, 'fields': fields}


def read_field_layout():
    # Missing settings preserve the existing HUD. Three zeros explicitly hide it.
    try:
        directory = _layout_directory()
        try:
            fd = os.open('panel-fields', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                return None
            data = source.read(FIELD_LAYOUT_ROWS + 1)
            if len(data) == FIELD_LAYOUT_ROWS and max(data) < len(FIELD_IDS):
                return data
            return data if len(data) == 3 and max(data) <= 3 else None
    except OSError:
        return None


class PanelSettings:
    def __init__(self, read_station, save_station, reporting=widget_reporting, radio=read_ground_status,
                 *, external_rf=False):
        self.read_station = read_station
        self.save_station = save_station
        self.reporting = reporting
        self.radio = radio
        self.external_rf = external_rf
        self.replies = OrderedDict()
        self._ground = None
        self._digest = None

    def _profile(self):
        identity = _ground_identity()
        if identity is None:
            return None, None
        if self._ground != identity:
            with identity[0].open('rb') as image:
                info = os.fstat(image.fileno())
                if identity[1:] != (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns):
                    return None, None
                digest = hashlib.file_digest(image, 'sha256').hexdigest()
            self._digest = digest if digest in (GROUND_SHA256, MAX_19_2_17_GROUND_SHA256) else None
            self._ground = identity
        if self._digest is None or _ground_identity() != identity:
            return None, None
        return identity, self._digest

    def _sample(self, *, linked_row=False):
        identity, digest = self._profile()
        if identity is None:
            return GroundRF(None, None)
        modern = digest == MAX_19_2_17_GROUND_SHA256
        # Preserve the original 19.2.14 row poll after its linked STATUS.
        # The independent read and 19.2.17 require the same local and peer
        # IDs on both sides of DEBUG. A response tag is opaque on 19.2.17.
        bracket = modern or not linked_row
        if bracket:
            before = _linked_pair()
            if before is None:
                return GroundRF(None, None)
        packet = _loopback(DEBUG_REQUEST)
        frequency = _decode_frequency(packet, tagged=modern)
        if (frequency is None or (bracket and _linked_pair() != before)
                or _ground_identity() != identity):
            return GroundRF(None, None)
        # Local 76-byte record, offset +10. Never infer watts or use peer power.
        return GroundRF(frequency, packet[18 + 10] if modern else None)

    def read_rf(self):
        """One linked Ground observation. Neither field is cached across calls."""
        try:
            return self._sample()
        except (OSError, ValueError):
            return GroundRF(None, None)

    def read_ground_tx_setting_dbm(self) -> int | None:
        """Return the local configured TX setting, independent of link and DEBUG."""
        try:
            identity, digest = self._profile()
            if digest != MAX_19_2_17_GROUND_SHA256:
                return None
            packet = _loopback(POWER_SETTING_REQUEST)
            if (len(packet) != 21 or packet[:5] != b'\xaa\x02\x00\x00\x00'
                    or packet[5:9] != POWER_SETTING_REQUEST[5:9] or any(packet[13:17])
                    or packet[18] != 0 or packet[19] not in _GROUND_SETTINGS_DBM
                    or packet[20] != 0xbb or _ground_identity() != identity):
                return None
            checksum = 0xff
            for byte in packet[:17]:
                checksum ^= byte
            return packet[19] if packet[17] == checksum else None
        except (OSError, ValueError):
            return None

    def _frequency(self):
        return self._sample(linked_row=True).frequency_mhz

    def _rows(self, sequence, panel_layout=None):
        # Stateless polls never share the MSL write replay cache. Selectors
        # 1..4 are rendered locally. The renderer gates 1..3 on live reporting.
        deadline = time.monotonic() + .9
        # A panel with saved settings owns its selectors. Never overwrite
        # the station layout used by older firmware or reread it for this poll.
        local = panel_layout is not None
        layout = panel_layout if local else (read_field_layout() or DEFAULT_ROWS)
        if len(layout) == 3:
            layout = bytes([4]) + layout
        data = bytearray(32)
        data[:4] = layout
        metres = 0.
        if self.read_station is not None and (local or 6 in layout):
            from station_msl import Failure, valid_elevation
            try:
                current = self.read_station()
                home = current['home_msl_m']
                if valid_elevation(home) and (current['running'] is False or
                        (current['running'] is True and current['active_home_msl_m'] == home)):
                    metres = home
                    data[4] |= 2
            except (Failure, OSError, KeyError, TypeError, ValueError):
                pass
        if local or 5 in layout or 7 in layout:
            try:
                mcs, _ = self.radio()
                # A non-sentinel receive MCS is emitted only for a linked
                # STATUS. Without this evidence, do not display cached RF.
                if type(mcs) is int and 0 <= mcs < 255:
                    if local or 5 in layout:
                        data[4] |= 1
                        data[5] = mcs
                    if (local or 7 in layout) and not self.external_rf:
                        frequency = self._frequency()
                        if frequency is not None:
                            data[4] |= 4
                            struct.pack_into('<H', data, 6, frequency)
            except (OSError, ValueError):
                pass
        if time.monotonic() >= deadline:
            return None
        return message(PANEL_SNAPSHOT if local else ROW_SNAPSHOT, sequence, metres, bytes(data))

    def handle(self, data):
        request = unpack(data)
        if request is None:
            return None
        kind, sequence, value, revision = request
        if kind == PANEL_ROWS:
            layout = revision[:FIELD_LAYOUT_ROWS]
            if value != 0 or any(revision[FIELD_LAYOUT_ROWS:]) or any(i >= len(FIELD_IDS) for i in layout):
                return None
            return self._rows(sequence, layout)
        if kind == ROWS:
            return self._rows(sequence) if value == 0 and not any(revision) else None
        if kind == FIELDS:
            if value != 0 or any(revision) or not self.reporting():
                return None
            layout = read_field_layout()
            if layout is None or len(layout) != 3:
                return None
            return message(FIELD_LAYOUT, sequence, revision=layout + bytes(29))
        if kind in (REPORT, REPORT_WITH_BARS):
            if value != 0 or any(revision):
                return None
            # A status inquiry is always live. Its nonce must never evict or
            # replay the cached acknowledgment of an in-progress MSL write.
            if not self.reporting():
                return message(WAITING, sequence)
            try:
                mcs, bars = self.radio()
            except OSError:
                mcs, bars = None, None
            raw = mcs if type(mcs) is int and 0 <= mcs < 255 else 0xff
            if kind == REPORT:
                return message(REPORTING, sequence, revision=bytes([raw]) + bytes(31))
            level = bars if type(bars) is int and 0 <= bars <= 4 else 0xff
            return message(REPORTING_WITH_BARS, sequence, revision=bytes([raw, level]) + bytes(30))
        if kind not in (GET, SET) or (kind == GET and (value != 0 or any(revision))):
            return None
        if self.read_station is None or (kind == SET and self.save_station is None):
            return None
        if sequence in self.replies:
            original, reply = self.replies[sequence]
            return reply if original == data else None
        # Don't call the writer twice when its initial reply crossed a service restart.
        try:
            if kind == GET:
                result = self.read_station()
                home = result['home_msl_m']
                reply = message(UNSET if home is None else STORED, sequence,
                                0 if home is None else home, bytes.fromhex(result['revision']))
            else:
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


def _panel_query(name, request):
    import fcntl
    info = RUNTIME.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise RuntimeError('Tracker runtime directory owner or permissions invalid')
    path = RUNTIME / f'panel-{name}.sock'
    target = str(RUNTIME / 'panel-reply.sock')
    with (RUNTIME / f'panel-{name}.lock').open('a') as lock, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path.unlink(missing_ok=True)
        sock.bind(str(path))
        try:
            sock.connect(target)
            sock.settimeout(6 if name == 'peer' and request[1] == 2 else 2)
            sock.send(request)
            data = sock.recv(47 if name == 'options' else 39 if name == 'peer' else 22)
        finally:
            path.unlink(missing_ok=True)
    return data


def _panel_build():
    nonce = os.urandom(4)
    if not any(nonce):
        raise RuntimeError('Missing build nonce')
    data = _panel_query('options', nonce)
    if (len(data) != 39 or data[0] != 1 or data[1] not in (1, 2) or data[2] not in (4, 5)
            or data[3:7] != nonce or not any(data[7:])):
        raise ValueError('Unverified panel build')
    return data[:3] + data[7:]


def _valid_options(options):
    return (len(options) == 9 and all(v in (0, 2, 3, 4, 6, 10, 11, 12, 13) for v in options[:5])
            and all(v < len(FIELD_IDS) for v in options[5:]))


def _options_exchange(build, update=None):
    txn = os.urandom(8)
    if not any(txn):
        raise RuntimeError('Missing transaction ID')
    header = bytes((1, 1 if update is None else 2)) + txn
    request = header + (bytes(27) if update is None else update) + bytes(1)
    data = _panel_query('options', request)
    if (len(data) != 46 or data[:10] != header or data[37] or data[38:] != build[3:11]
            or data[10] & 1 or not any(data[10:16]) or not any(data[16:24])
            or not _valid_options(data[28:37])):
        raise ValueError('Panel settings unavailable or changed')
    return data[10:37]


def _options_document(build, state):
    # An opaque revision binds the complete read. Keep panel identity local.
    return dict(revision=hashlib.sha256(build + state).hexdigest(),
                costume='C0' + str(build[1]), factory='1.18.' + str(build[2]),
                digest=build[3:].hex(), generation=int.from_bytes(state[14:18], 'big'),
                buttons=list(state[18:23]), fields=list(state[23:]))


def panel_options(expected=None, selectors=None):
    """Read, or apply exactly one change bound to an inspected configuration."""
    build = _panel_build()
    state = _options_exchange(build)
    if expected is not None or selectors is not None:
        if (expected != _options_document(build, state)['revision'] or type(selectors) is not list
                or any(type(i) is not int or not 0 <= i <= 255 for i in selectors)
                or not _valid_options(bytes(selectors))):
            raise ValueError('Inspect current panel settings before saving')
        generation = int.from_bytes(state[14:18], 'big')
        if generation == 0xffffffff:
            raise ValueError('Panel settings generation exhausted')
        wanted = state[:14] + (generation + 1).to_bytes(4, 'big') + bytes(selectors)
        if _options_exchange(build, state[:18] + bytes(selectors)) != wanted:
            raise ValueError('Panel save result uncertain')
        state = _options_exchange(build)
        if state != wanted:
            raise ValueError('Panel save readback differs')
    if _panel_build() != build:
        raise ValueError('Panel build changed')
    return _options_document(build, state)


def decode_panel_status(data):
    """Older Tracker apps expose the local identity but no partner addresses."""
    if (len(data) != 12 or data[:2] != bytes((1, 3)) or data[2] > 1 or
            data[3] > 1 or data[11] > 1 or data[5] & 1 or
            (not data[2] and (any(data[5:11]) or data[11]))):
        raise ValueError('Invalid Tracker status')
    mac = data[5:11]
    return dict(ready=bool(data[2]), forwarding=bool(data[3]), sources=data[4],
                local=mac.hex(':').upper() if any(mac) else None, linked=bool(data[11]))


def read_panel_status():
    return decode_panel_status(_panel_query('status', b'STAT?'))


def read_recovery():
    nonce = os.urandom(4)
    data = _panel_query('recovery', b'BOOT?' + nonce)
    if (len(data) != 7 or data[0] != 1 or data[1] not in (1, 2) or
            data[2] not in (0, 4, 5) or data[3:] != nonce):
        raise ValueError('Invalid panel recovery reply')
    return {'mode': 'default' if data[1] == 1 else 'tracker',
            'stock': f'1.18.{data[2]}' if data[2] else None}


def read_pairing():
    try:
        data = _panel_query('pairing', b'PAIR?')
    except socket.timeout:
        # Older 0x71 replies expose local identity and link activity only.
        return {'status_only': read_panel_status()}
    if len(data) != 21 or data[0] != 1 or data[1] & ~7 or data[2] > 2:
        raise ValueError('Invalid panel pairing reply')
    flags, state = data[1:3]
    result = {}
    for name, start, present in (('local', 3, flags & 1), ('effective', 9, flags & 2), ('saved', 15, state == 1)):
        mac = data[start:start+6]
        if (bool(any(mac)) != bool(present)) or mac[0] & 1:
            raise ValueError('Invalid panel pairing address')
        result[name] = mac.hex(':').upper() if present else None
    result.update(saved_state=('absent', 'valid', 'unavailable')[state], linked=bool(flags & 4))
    return result


# Runtime pairing is separate from the read-only PAIR? status request.
PEER = struct.Struct('<BBBB8s8s6s6s6s')


def _peer_exchange(op, challenge=bytes(8), panel=bytes(6), expected=bytes(6), candidate=bytes(6)):
    transaction = os.urandom(8)
    if not any(transaction):
        raise RuntimeError('Invalid transaction ID')
    request = PEER.pack(1, op, 0, 0, transaction, challenge, panel, expected, candidate)
    reply = _panel_query('peer', request)
    if len(reply) != PEER.size:
        raise ValueError('Invalid pairing response size')
    version, action, code, reserved, tag, token, local, current, target = PEER.unpack(reply)
    if (version != 1 or action != op or reserved or tag != transaction or code > 7 or
            target != candidate or (op == 2 and (token != challenge or local != panel))):
        raise ValueError('Unmatched pairing response')
    if code:
        raise RuntimeError('Panel pairing rejected', code)
    if (not any(local) or not any(token) or local[0] & 1 or current[0] & 1 or local == current):
        raise ValueError('Invalid panel peer observation')
    return local, current, token


def inspect_peer():
    """Identify the panel and its effective peer. Does not change a pairing."""
    panel, current, _ = _peer_exchange(1)
    return dict(panel=panel.hex(':').upper(), peer=current.hex(':').upper() if any(current) else None)


def replace_peer(panel, expected, candidate):
    """Require the reviewed panel and previous peer. Never retry an uncertain write."""
    def address(value):
        if not isinstance(value, str) or len(value) != 17:
            raise ValueError('Invalid station address')
        data = bytes.fromhex(value.replace(':', ''))
        if len(data) != 6 or value.upper() != data.hex(':').upper() or not any(data) or data[0] & 1:
            raise ValueError('Invalid station address')
        return data
    local, old, new = address(panel), bytes(6) if expected is None else address(expected), address(candidate)
    if new in (old, local) or local == old:
        raise ValueError('Select a different AAT station')
    observed, current, token = _peer_exchange(1)
    if (observed, current) != (local, old):
        raise ValueError('Panel or previous peer changed')
    try:
        _peer_exchange(2, token, local, old, new)
    except (TimeoutError, ValueError, RuntimeError, OSError) as error:
        try:
            latest = inspect_peer()
        except (ValueError, RuntimeError, OSError):
            latest = None
        raise RuntimeError('Replacement not confirmed', latest) from error
    latest = inspect_peer()
    if latest != dict(panel=panel.upper(), peer=candidate.upper()):
        raise RuntimeError('Replacement readback differs')
    return latest


def serve(*, panel_only=False, active=None):
    """Answer the sole UART bridge. Never open the serial device here."""
    import fcntl
    if panel_only:
        settings = PanelSettings(None, None, reporting=lambda: False)
    else:
        from station_msl import read_station, save_station
        settings = PanelSettings(read_station, save_station)
    os.umask(0o077)
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    info = RUNTIME.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise RuntimeError('Tracker runtime directory owner or permissions invalid')
    address = str(RUNTIME / 'panel-station.sock')
    peer = str(RUNTIME / 'panel-reply.sock')
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with (RUNTIME / 'panel-station.lock').open('a') as lock, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = Path(address)
        # The independent provider has no authority to remove a previous
        # endpoint. Keep the station's existing locked restart behavior.
        if not panel_only:
            path.unlink(missing_ok=True)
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
            while not stopping and (active is None or active()):
                if not retained():
                    raise RuntimeError('Panel worker socket changed')
                try:
                    data, sender = sock.recvfrom(SIZE + 1)
                except socket.timeout:
                    continue
                if sender != peer:
                    continue
                if not retained():
                    raise RuntimeError('Panel worker socket changed')
                reply = settings.handle(data)
                if reply:
                    try:
                        sock.sendto(reply, socket.MSG_DONTWAIT, peer)
                    except (BlockingIOError, ConnectionRefusedError, FileNotFoundError):
                        # The UART process reconnects after a receiver configuration change.
                        pass
        finally:
            try:
                if retained():
                    path.unlink(missing_ok=True)
            finally:
                os.close(endpoint)


def main(argv=None):
    import argparse
    import json
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--read-pairing', action='store_true')
    modes.add_argument('--panel-only', action='store_true',
                       help='Serve display status without Tracker or station settings')
    args = parser.parse_args(argv)
    if args.read_pairing:
        try:
            print(json.dumps(read_pairing()))
        except (OSError, ValueError, RuntimeError) as error:
            parser.exit(1, f'Panel pairing readback unavailable: {error}\n')
    else:
        serve(panel_only=args.panel_only)


if __name__ == '__main__':
    main()
