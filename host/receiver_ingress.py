"""Translate passive receiver UDP records into panel snapshots over a duplex SSH pipe."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import math
from queue import Empty, Full, Queue
import subprocess
import sys
from threading import Event, Thread
from types import SimpleNamespace
import time
import xml.etree.ElementTree as ET

from cot_xml import parse_cot_xml

from bridge import Bridge, WIRE, mav_parser, mavlink, read_crsf
from tak_identity import mesh_report
from widget_status import WidgetStatus

# MAX panel link is 115200 baud, 8N1. Each 129-byte snapshot becomes a
# 138-byte UART frame; 8 per 1/6 second uses at most 6624 bytes/second.
SNAPSHOT_PERIOD = 1 / 3
AIRCRAFT_PERIOD = 1 / 6
MAX_FRAMES_PER_TICK = 8
AIRCRAFT_KEY = ('crsf', 'tap/aircraft:0')
CLOCK_FLOOR = 1767225600
CLOCK_JUMP_TOLERANCE = 2.0
COT_FUTURE_TOLERANCE = 5.0
CLOCK_STABILITY_SECONDS = 2.0


def cot_source_id(uid):
    # CoT identity survives expiry, bridge restart and a change of NIC.
    digest = sha256(uid.encode('utf-8')).digest()
    return int.from_bytes(digest[:4], 'little') | 0x80000000


def source_id_for(key):
    if key[0] == 'cot':
        return cot_source_id(key[1])
    digest = sha256(repr(key).encode('utf-8')).digest()
    return (int.from_bytes(digest[:4], 'little') & 0x7fffffff) or 1


class Ingress:
    def __init__(self, home_msl, hae_offset, crsf_msl, widget_status=None, geoid_grid=None):
        self.positions = None if home_msl is None else Bridge(home_msl, hae_offset, crsf_msl, geoid_grid)
        self.widget_status = widget_status
        self.pipe_counts = {kind: dict.fromkeys(('cot', 'crsf', 'mav'), 0)
                            for kind in ('position', 'heartbeat')}
        self.next_due = {}
        self.scheduler_cursor = None
        self.aircraft_sent_revision = None
        self.clock_sample = None
        self.clock_ready_after = None
        self.parsers = {}
        self.sources = {}
        self.tap_crsf_buffer = bytearray()
        self.encoder = mavlink.MAVLink(None, srcSystem=250, srcComponent=191)

    def valid_cot_clock(self):
        """Withdraw CoT on invalid UTC or wall-clock jumps, preserving other feeds."""
        wall, mono = time.time(), time.monotonic()
        valid = math.isfinite(wall) and math.isfinite(mono) and wall >= CLOCK_FLOOR
        jumped = (self.clock_sample is not None and
                  (mono < self.clock_sample[1] or
                   abs((wall - self.clock_sample[0]) - (mono - self.clock_sample[1])) > CLOCK_JUMP_TOLERANCE))
        self.clock_sample = (wall, mono) if math.isfinite(wall) and math.isfinite(mono) else None
        if not valid or jumped:
            self.clock_ready_after = mono + CLOCK_STABILITY_SECONDS if math.isfinite(mono) else None
            for key in list(self.sources):
                if key[0] == 'cot':
                    del self.sources[key]
            if self.positions is not None:
                for key in list(self.positions.sources):
                    if key[0] == 'cot':
                        del self.positions.sources[key]
            if self.widget_status is not None:
                self.widget_status.clear_protocol('cot')
        if not valid or jumped or (self.clock_ready_after is not None and mono < self.clock_ready_after):
            return None
        self.clock_ready_after = None
        return wall

    def reset_tap(self):
        """Discard incomplete frames and withdraw this local tap's snapshots."""
        self.tap_crsf_buffer.clear()
        self.aircraft_sent_revision = None
        self.parsers.pop('tap/aircraft:0', None)
        for key in list(self.sources):
            if key[0] in ('crsf', 'mav') and key[1] == 'tap/aircraft:0':
                del self.sources[key]
        if self.positions is not None:
            for table in (self.positions.sources, self.positions.mav_gps,
                          self.positions.crsf_gps, self.positions.crsf_altitude):
                for key in list(table):
                    if key[0] in ('crsf', 'mav') and key[1] == 'tap/aircraft:0':
                        del table[key]

    def tap_record(self, line):
        if line == b'TRACKER_TAP_RESET':
            self.reset_tap()
            return
        try:
            tag, at, encoded = line.split()
            captured = int(at) / 1000
            age = time.monotonic() - captured
            if tag != b'TRACKER_TAP' or not 0 <= age <= 0.5 or len(encoded) > 16384:
                self.reset_tap()
                return
            data = bytes.fromhex(encoded.decode('ascii'))
        except (ValueError, UnicodeError):
            self.reset_tap()
            return
        self.datagram(b'14550 tap aircraft:0 ' + encoded)
        self.crsf_input(data, 'tap/aircraft:0', 'CRSF aircraft', self.tap_crsf_buffer)

    def source(self, key, label, ttl=3.0, *, display_name=None):
        if ttl <= 0:
            return
        now = time.monotonic()
        if key not in self.sources and len(self.sources) >= 100:
            return
        source_id = source_id_for(key)
        self.sources[key] = (source_id, now + min(3.0, ttl), label)
        if self.widget_status is not None:
            self.widget_status.observe(source_id, display_name or label, key[0], now)
        return source_id

    def align_position(self, key, source_id, label):
        entry = self.positions.sources.get(key)
        if entry is not None:
            self.positions.sources[key] = (source_id, entry[1], label, *entry[3:])

    def datagram(self, line):
        try:
            port, interface, peer, binary = line.split()
            port = int(port)
            origin = f'{interface.decode()}/{peer.decode()}'
            data = bytes.fromhex(binary.decode())
            if port in (4242, 6969):
                now_utc = self.valid_cot_clock()
                if now_utc is None:
                    return
                coordinates = None
                if data.startswith(b'\xbf'):
                    uid, callsign, ttl, coordinates = mesh_report(data, now=now_utc, future_tolerance=COT_FUTURE_TOLERANCE)
                else:
                    event = parse_cot_xml(data)
                    if event.tag != 'event':
                        return
                    uid = event.attrib['uid']
                    for field in ('time', 'start'):
                        if field in event.attrib:
                            when = datetime.fromisoformat(event.attrib[field].replace('Z', '+00:00'))
                            if when.tzinfo is None or when.utcoffset() is None:
                                return
                            if when.timestamp() > now_utc + COT_FUTURE_TOLERANCE:
                                return
                    expiry = datetime.fromisoformat(event.attrib['stale'].replace('Z', '+00:00'))
                    if expiry.tzinfo is None or expiry.utcoffset() is None:
                        return
                    ttl = expiry.timestamp() - now_utc
                    contact = event.find('detail/contact')
                    callsign = contact.get('callsign', '').strip() if contact is not None else ''
                if not uid:
                    return
                name = callsign or uid
                key = ('cot', uid)
                # The Elecrow splits the prefix into its protocol column. Only the
                # name changes on a rename; the event UID remains the identity.
                label = 'CoT ' + name
                source_id = self.source(key, label, ttl, display_name=name)
                if source_id is not None and self.positions is not None:
                    if data.startswith(b'\xbf'):
                        if coordinates is not None:
                            self.positions.cot_position(key, label, ttl, *coordinates)
                    else:
                        self.positions.cot(data, origin, now=now_utc)
                    self.align_position(key, source_id, label)
            elif port == 14550:
                parser = self.parsers.get(origin)
                if parser is None:
                    if len(self.parsers) >= 100:
                        return
                    parser = self.parsers[origin] = mav_parser()
                for msg in parser.parse_buffer(data) or ():
                    kind = msg.get_type()
                    # pymavlink returns UNKNOWN_* before validating the frame's
                    # CRC and gives it a default 0/0 source. A mixed CRSF byte
                    # stream can therefore otherwise invent a MAVLink row.
                    if kind == 'BAD_DATA' or kind.startswith('UNKNOWN_'):
                        continue
                    key = ('mav', origin, msg.get_srcSystem())
                    label = f'MAV {msg.get_srcSystem()}/{msg.get_srcComponent()}'
                    source_id = self.source(key, label)
                    if source_id is not None and self.positions is not None:
                        self.positions.mav(msg, origin)
                        self.align_position(key, source_id, label)
            elif port == 9100:
                self.crsf_input(data, origin, 'CRSF ' + peer.decode().split(':')[0])
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError, ET.ParseError):
            return

    def crsf_input(self, data, origin, label, pending=None):
        def position(payload):
            key = ('crsf', origin)
            source_id = self.source(key, label)
            if source_id is not None and self.positions is not None:
                self.positions.crsf(payload, origin, label)
                self.align_position(key, source_id, label)

        def barometric(payload):
            key = ('crsf', origin)
            if self.positions is not None:
                self.positions.crsf_baro(payload, origin)
                if key in self.sources:
                    self.align_position(key, self.sources[key][0], label)

        buffer = bytearray() if pending is None else pending
        buffer.extend(data)
        read_crsf(buffer, SimpleNamespace(crsf=position, crsf_baro=barometric))

    def snapshots(self):
        for _, _, snapshot in self._snapshot_records():
            yield snapshot

    def _snapshot_records(self):
        self.valid_cot_clock()
        now = time.monotonic()
        for key, (source_id, expires, label) in list(self.sources.items()):
            ttl = int((expires - now) * 1000)
            if ttl <= 0:
                del self.sources[key]
                continue
            if self.positions is not None and key in self.positions.sources:
                continue
            heartbeat = mavlink.MAVLink_heartbeat_message(
                mavlink.MAV_TYPE_GENERIC, mavlink.MAV_AUTOPILOT_INVALID,
                0, 0, mavlink.MAV_STATE_STANDBY, 3).pack(self.encoder)
            yield 'heartbeat', key[0], WIRE.pack(1, source_id, ttl, label.encode('ascii', 'replace')[:24],
                                                 len(heartbeat), heartbeat)
        if self.positions is not None:
            for protocol, snapshot in self.positions.snapshots_by_protocol():
                yield 'position', protocol, snapshot

    def _write_snapshot(self, stream, record):
        kind, protocol, snapshot = record
        remaining = memoryview(snapshot)
        while remaining:
            written = stream.write(remaining)
            if written is None or not 0 < written <= len(remaining):
                raise OSError('Tracker ingress pipe made no write progress')
            remaining = remaining[written:]
        stream.flush()
        self.pipe_counts[kind][protocol] += 1

    def write_snapshots(self, stream):
        """Compatibility helper: write one complete current snapshot per source."""
        for record in self._snapshot_records():
            if stream is not None:
                self._write_snapshot(stream, record)

    def write_due_snapshots(self, stream, now):
        """Fairly pace live snapshots without retaining a queue of stale frames."""
        self.valid_cot_clock()
        if self.positions is not None:
            self.positions.prune()
        for key, (_, expires, _) in list(self.sources.items()):
            if expires <= now:
                del self.sources[key]
        if stream is None:
            return
        aircraft_revision = None
        if self.positions is not None and AIRCRAFT_KEY in self.positions.sources:
            if self.positions.crsf_msl:
                aircraft_revision = (self.positions.sources[AIRCRAFT_KEY][1],)
            else:
                gps = self.positions.crsf_gps.get(AIRCRAFT_KEY)
                baro = self.positions.crsf_altitude.get(AIRCRAFT_KEY)
                if gps is not None and baro is not None:
                    aircraft_revision = (gps[0], baro[0])
        candidates = {}
        active = set()
        for key, (source_id, _, _) in self.sources.items():
            schedule_key = (key[0], source_id)
            active.add(schedule_key)
            is_position = self.positions is not None and key in self.positions.sources
            is_aircraft = key == AIRCRAFT_KEY and is_position
            if is_aircraft and (aircraft_revision is None or aircraft_revision == self.aircraft_sent_revision):
                continue
            if now + 1e-6 >= self.next_due.get(schedule_key, 0):
                candidates[schedule_key] = (key, is_position, is_aircraft)
        self.next_due = {key: due for key, due in self.next_due.items() if key in active}
        aircraft = [key for key in candidates if candidates[key][2]]
        ordered = sorted(key for key in candidates if not candidates[key][2])
        if self.scheduler_cursor is not None:
            ordered = ([key for key in ordered if key > self.scheduler_cursor] +
                       [key for key in ordered if key <= self.scheduler_cursor])
        selected = aircraft[:1] + ordered[:MAX_FRAMES_PER_TICK - min(1, len(aircraft))]
        selected_positions = {candidates[key][0] for key in selected if candidates[key][1]}
        position_frames = dict(self.positions.snapshots_by_key(selected_positions)) if selected_positions else {}
        for schedule_key in selected:
            key, is_position, is_aircraft = candidates[schedule_key]
            if is_position:
                snapshot = position_frames.get(key)
                if snapshot is None:
                    continue
                kind = 'position'
            else:
                source_id, expires, label = self.sources[key]
                ttl = int((expires - time.monotonic()) * 1000)
                if ttl <= 0:
                    continue
                heartbeat = mavlink.MAVLink_heartbeat_message(
                    mavlink.MAV_TYPE_GENERIC, mavlink.MAV_AUTOPILOT_INVALID,
                    0, 0, mavlink.MAV_STATE_STANDBY, 3).pack(self.encoder)
                snapshot = WIRE.pack(1, source_id, ttl, label.encode('ascii', 'replace')[:24],
                                     len(heartbeat), heartbeat)
                kind = 'heartbeat'
            self._write_snapshot(stream, (kind, key[0], snapshot))
            self.next_due[schedule_key] = now + (AIRCRAFT_PERIOD if is_aircraft else SNAPSHOT_PERIOD)
            if is_aircraft:
                self.aircraft_sent_revision = aircraft_revision
            else:
                self.scheduler_cursor = schedule_key


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home-msl', type=float)
    parser.add_argument('--hae-minus-msl', type=float)
    parser.add_argument('--geoid-grid', help='Local GTX grid for per-source HAE to MSL')
    parser.add_argument('--crsf-msl', action='store_true')
    parser.add_argument('--widget-status-json', help='Publish Tracker source status to a local JSON file')
    parser.add_argument('--monitor-only', action='store_true',
                        help='Read a capture-only stream without writing snapshots back')
    parser.add_argument('--serial-rx', help='Dedicated receive-only adapter, wired RX and ground')
    parser.add_argument('--serial-protocol', choices=('mav', 'crsf', 'auto'), default='auto')
    parser.add_argument('--serial-baud', type=int, default=420000)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command:
        parser.error('a receiver ingress SSH command is required')
    for name, value in (('--home-msl', args.home_msl), ('--hae-minus-msl', args.hae_minus_msl)):
        if value is not None and (not math.isfinite(value) or abs(value) > 100000):
            parser.error(f'{name} must be finite and within ±100,000 m')
    if args.monitor_only and not args.widget_status_json:
        parser.error('--monitor-only requires --widget-status-json')
    if args.geoid_grid and (args.hae_minus_msl is not None or args.home_msl is None):
        parser.error('--geoid-grid requires home MSL and cannot be combined with a fixed offset')
    if args.monitor_only and (args.home_msl is not None or args.hae_minus_msl is not None or args.crsf_msl or args.geoid_grid):
        parser.error('position output options are unavailable in monitor mode')
    status = WidgetStatus(args.widget_status_json) if args.widget_status_json else None
    if args.geoid_grid:
        from egm96_grid import GeoidGrid
        try:
            grid = GeoidGrid(args.geoid_grid, 'c02a6eb70a7a78efebe5adf3ade626eb75390e170bb8b3f36136a2c28f5326a0')
        except (OSError, ValueError) as error:
            parser.error(f'cannot load geoid grid: {error}')
    else:
        grid = None
    ingress = Ingress(args.home_msl, args.hae_minus_msl, args.crsf_msl, status, grid)
    from contextlib import ExitStack
    from serial import Serial

    with ExitStack() as resources:
        tap = (resources.enter_context(Serial(args.serial_rx, args.serial_baud, timeout=0,
                                              exclusive=True))
               if args.serial_rx else None)
        return run(command, ingress, tap, args.serial_protocol, monitor_only=args.monitor_only)


def read_receiver_output(stdout, chunks, stopped):
    while not stopped.is_set():
        try:
            received = stdout.read(65536)
        except OSError as exc:
            received = exc
        while not stopped.is_set():
            try:
                chunks.put(received, timeout=0.2)
                break
            except Full:
                continue
        if not received or isinstance(received, OSError):
            return


def run(command, ingress, tap, protocol, *, monitor_only=False):
    serial_buffer = bytearray()
    input_stream = subprocess.DEVNULL if monitor_only else subprocess.PIPE
    with subprocess.Popen(command, stdin=input_stream, stdout=subprocess.PIPE,
                          bufsize=0) as process:
        chunks = Queue(maxsize=16)
        stopped = Event()
        reader = Thread(target=read_receiver_output, args=(process.stdout, chunks, stopped),
                        daemon=True)
        reader.start()
        try:
            pending = bytearray()
            next_snapshot = time.monotonic()
            next_status = next_snapshot
            status_error = False
            capture_ready = not monitor_only
            while True:
                try:
                    until_snapshot = max(0, next_snapshot - time.monotonic())
                    received = chunks.get(timeout=min(0.2, until_snapshot))
                except Empty:
                    received = None
                if isinstance(received, OSError):
                    raise received
                if received == b'':
                    return process.wait()
                if received is not None:
                    pending.extend(received)
                    while (end := pending.find(b'\n')) >= 0:
                        line = pending[:end].strip()
                        del pending[:end+1]
                        if line == b'TRACKER_CAPTURE_READY':
                            capture_ready = True
                        elif capture_ready and line.startswith(b'TRACKER_TAP'):
                            ingress.tap_record(line)
                        elif capture_ready:
                            ingress.datagram(line)
                    if len(pending) > 32768:
                        pending.clear()
                if tap is not None and (data := tap.read(4096)):
                    if protocol in ('mav', 'auto'):
                        ingress.datagram(b'14550 serial tap:0 ' + data.hex().encode())
                    if protocol in ('crsf', 'auto'):
                        ingress.crsf_input(data, 'serial/tap:0', 'CRSF serial', serial_buffer)
                now = time.monotonic()
                if now >= next_snapshot:
                    ingress.write_due_snapshots(process.stdin, now)
                    next_snapshot = now + AIRCRAFT_PERIOD
                if capture_ready and ingress.widget_status is not None and now >= next_status:
                    try:
                        ingress.widget_status.publish(now, pipe_counts=None if monitor_only else ingress.pipe_counts)
                        status_error = False
                    except OSError as exc:
                        if not status_error:
                            print(f'Tracker status write failed: {exc}', file=sys.stderr)
                        status_error = True
                    next_status = now + 1
        finally:
            stopped.set()
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            reader.join(timeout=1)


if __name__ == '__main__':
    sys.exit(main())
