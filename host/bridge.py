#!/usr/bin/env python3
"""Normalize live VRX telemetry and send source snapshots to the MATC+ relay."""
import argparse
import binascii
import math
import secrets
import selectors
import socket
import struct
import time
import xml.etree.ElementTree as ET

from cot_xml import parse_cot_xml

import serial
from pymavlink.dialects.v10 import common as mavlink

STALE = 3.0
MAX_SOURCES = 100
CRSF_PAIR_MAX_AGE = 1.0
WIRE = struct.Struct("<BIH25sB96s")


class Bridge:
    def __init__(self, home_msl, hae_offset, crsf_msl, geoid_grid=None):
        self.home = home_msl
        self.hae_offset = hae_offset
        self.geoid_grid = geoid_grid
        self.crsf_msl = crsf_msl
        self.sources = {}
        self.mav_gps = {}
        self.crsf_gps = {}
        self.crsf_altitude = {}
        self.next_id = secrets.randbelow(2**31) + 1
        self.encoder = mavlink.MAVLink(None, srcSystem=250, srcComponent=191)

    def update(self, key, label, lat, lon, msl, fix=0, sats=255, *, lifetime=STALE):
        if not all(math.isfinite(x) for x in (lat, lon, msl)):
            return
        if abs(lat) > 90 or abs(lon) > 180 or abs(msl) > 100000:
            return
        now = time.monotonic()
        previous = self.sources.get(key)
        if previous is None and len(self.sources) >= MAX_SOURCES:
            return
        source_id = previous[0] if previous else self.next_id
        if previous is None:
            self.next_id += 1
        self.sources[key] = (source_id, now + min(lifetime, STALE) - STALE, label, lat, lon, msl, fix, sats)

    def cot_position(self, key, label, ttl, lat, lon, hae):
        if ttl <= 0 or hae in (999999, 9999999):
            return
        try:
            offset = self.geoid_grid.offset(lat, lon) if self.geoid_grid else self.hae_offset
        except (ValueError, OverflowError):
            return
        if offset is not None:
            self.update(key, label, lat, lon, hae - offset, lifetime=ttl)

    def cot(self, data, _peer, *, now=None):
        if (self.hae_offset is None and self.geoid_grid is None) or len(data) > 8192:
            return
        try:
            event = parse_cot_xml(data)
            point = event.find("point")
            uid = event.attrib["uid"]
            if event.tag != "event" or point is None:
                return
            from datetime import datetime, timezone

            expires = datetime.fromisoformat(event.attrib["stale"].replace("Z", "+00:00"))
            if expires.tzinfo is None or expires.utcoffset() is None:
                return
            now = time.time() if now is None else now
            remaining = expires.timestamp() - now
            if remaining <= 0:
                return
            label = event.find("./detail/contact")
            label = label.get("callsign", uid) if label is not None else uid
            self.cot_position(("cot", uid), f"CoT {label}", remaining,
                              float(point.attrib["lat"]), float(point.attrib["lon"]),
                              float(point.attrib["hae"]))
        except (ET.ParseError, KeyError, ValueError, TypeError, OverflowError, OSError):
            return

    def mav(self, msg, origin):
        key = ("mav", origin, msg.get_srcSystem())
        label = f"MAV {origin}/{msg.get_srcSystem()}"
        if msg.get_type() == "GLOBAL_POSITION_INT":
            if msg.lat or msg.lon:
                self.update(key, label, msg.lat / 1e7, msg.lon / 1e7, msg.alt / 1000)
        elif msg.get_type() == "GPS_RAW_INT":
            if key in self.mav_gps or len(self.mav_gps) < MAX_SOURCES:
                self.mav_gps[key] = (time.monotonic(), msg.fix_type, msg.satellites_visible)
            if msg.fix_type >= 3 and (msg.lat or msg.lon):
                self.update(key, label, msg.lat / 1e7, msg.lon / 1e7, msg.alt / 1000)

    def crsf(self, payload, origin="serial", label="CRSF serial"):
        if len(payload) != 15:
            return
        lat, lon, _, _, alt, sats = struct.unpack(">iiHHHB", payload)
        key = ("crsf", origin)
        if not sats or (lat == 0 and lon == 0) or abs(lat) > 900000000 or abs(lon) > 1800000000:
            self.crsf_gps.pop(key, None)
            self.sources.pop(key, None)
            return
        if self.crsf_msl:
            self.update(key, label, lat / 1e7, lon / 1e7, alt - 1000, sats=sats)
            return
        self.prune()
        if key not in self.crsf_gps and len(self.crsf_gps) >= MAX_SOURCES:
            return
        self.crsf_gps[key] = (time.monotonic(), label, lat, lon, sats)
        self._combine_crsf(key)

    def crsf_baro(self, payload, origin="serial"):
        # TBS 0x09: two big-endian altitude bytes and one vertical-speed byte.
        if self.crsf_msl or len(payload) != 3:
            return
        packed = int.from_bytes(payload[:2], 'big')
        if packed == 0xffff:
            key = ("crsf", origin)
            self.crsf_altitude.pop(key, None)
            self.sources.pop(key, None)
            return
        relative_dm = (packed & 0x7fff) * 10 if packed & 0x8000 else packed - 10000
        key = ("crsf", origin)
        self.prune()
        if key not in self.crsf_altitude and len(self.crsf_altitude) >= MAX_SOURCES:
            return
        self.crsf_altitude[key] = (time.monotonic(), relative_dm)
        self._combine_crsf(key)

    def _combine_crsf(self, key):
        gps = self.crsf_gps.get(key)
        baro = self.crsf_altitude.get(key)
        if gps is None or baro is None:
            return
        now = time.monotonic()
        age = max(now - gps[0], now - baro[0])
        if not 0 <= age < CRSF_PAIR_MAX_AGE:
            return
        _, label, lat, lon, sats = gps
        # The calibrated launch altitude must match the antenna home elevation.
        self.update(key, label, lat / 1e7, lon / 1e7,
                    (round(self.home * 1000) + baro[1] * 100) / 1000,
                    sats=sats, lifetime=CRSF_PAIR_MAX_AGE-age)

    def prune(self):
        now = time.monotonic()
        for key, item in list(self.sources.items()):
            if now - item[1] >= STALE:
                del self.sources[key]
        for key, (received, _, _) in list(self.mav_gps.items()):
            if now - received >= STALE:
                del self.mav_gps[key]
        for cache in (self.crsf_gps, self.crsf_altitude):
            for key, record in list(cache.items()):
                if not 0 <= now - record[0] < STALE:
                    del cache[key]

    def snapshots(self):
        for _, snapshot in self.snapshots_by_protocol():
            yield snapshot

    def snapshots_by_protocol(self):
        for key, snapshot in self.snapshots_by_key():
            yield key[0], snapshot

    def snapshots_by_key(self, keys=None):
        self.prune()
        for key, (source_id, at, label, lat, lon, msl, fix, sats) in self.sources.items():
            if keys is not None and key not in keys:
                continue
            gps_status = self.mav_gps.get(key)
            if gps_status is not None:
                _, fix, sats = gps_status
            remaining = int((STALE - (time.monotonic() - at)) * 1000)
            if remaining <= 0:
                continue
            lat, lon, alt = round(lat * 1e7), round(lon * 1e7), round(msl * 1000)
            relative = alt - round(self.home * 1000)
            timestamp = time.monotonic_ns()
            messages = (
                mavlink.MAVLink_gps_raw_int_message(timestamp // 1000, fix, lat, lon, alt,
                                                    65535, 65535, 65535, 65535, sats),
                mavlink.MAVLink_global_position_int_message((timestamp // 1000000) & 0xFFFFFFFF,
                                                            lat, lon, alt, relative, 0, 0, 0, 65535),
            )
            frames = bytearray()
            for msg in messages:
                frames.extend(msg.pack(self.encoder))
                self.encoder.seq = (self.encoder.seq + 1) & 255
            ascii_label = label.encode("ascii", "replace")[:24]
            yield key, WIRE.pack(1, source_id, remaining, ascii_label, len(frames), frames)


def mav_parser():
    parser = mavlink.MAVLink(None)
    parser.robust_parsing = True
    return parser


def crc8(data):
    crc = 0
    for value in data:
        crc ^= value
        for _ in range(8):
            crc = ((crc << 1) ^ (0xD5 if crc & 0x80 else 0)) & 255
    return crc


def read_crsf(buffer, bridge):
    while len(buffer) >= 2:
        length = buffer[1]
        if not 2 <= length <= 62:
            del buffer[0]
            continue
        end = length + 2
        if len(buffer) < end:
            break
        if crc8(buffer[2:end - 1]) != buffer[end - 1]:
            del buffer[0]
            continue
        if buffer[2] == 2:
            bridge.crsf(buffer[3:end - 1])
        elif buffer[2] == 9 and hasattr(bridge, "crsf_baro"):
            bridge.crsf_baro(buffer[3:end - 1])
        del buffer[:end]


def udp_input(port, group, interface):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("", port))
    if group:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                        socket.inet_aton(group) + socket.inet_aton(interface))
    return sock


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--relay", required=True, help="Dedicated relay USB/UART device")
    ap.add_argument("--telemetry-serial")
    ap.add_argument("--serial-protocol", choices=("mav", "crsf"), default="crsf")
    ap.add_argument("--serial-baud", type=int, default=420000)
    ap.add_argument("--cot-port", type=int, default=6969)
    ap.add_argument("--cot-group")
    ap.add_argument("--cot-interface", default="0.0.0.0")
    ap.add_argument("--mav-port", type=int, default=14550)
    ap.add_argument("--home-msl", type=float, required=True)
    ap.add_argument("--hae-minus-msl", type=float)
    ap.add_argument("--crsf-msl", action="store_true")
    args = ap.parse_args()
    if not math.isfinite(args.home_msl) or abs(args.home_msl) > 100000:
        ap.error("provide a valid tracker home altitude in metres MSL")
    if args.telemetry_serial == args.relay:
        ap.error("telemetry input and relay output must use distinct devices")
    bridge = Bridge(args.home_msl, args.hae_minus_msl, args.crsf_msl)
    parsers = {}
    select = selectors.DefaultSelector()
    select.register(udp_input(args.cot_port, args.cot_group, args.cot_interface), 1, "cot")
    select.register(udp_input(args.mav_port, None, None), 1, "mav")
    relay = serial.Serial(args.relay, 460800, write_timeout=0.25)
    if args.telemetry_serial:
        telemetry = serial.Serial(args.telemetry_serial, args.serial_baud, timeout=0)
        select.register(telemetry, 1, args.serial_protocol)
    crsf_buffer = bytearray()
    next_send = time.monotonic()
    while True:
        bridge.prune()
        for key, _ in select.select(max(0, next_send - time.monotonic())):
            if key.fileobj is locals().get("telemetry"):
                data, origin = telemetry.read(4096), "serial"
            else:
                data, peer = key.fileobj.recvfrom(8193)
                origin = peer[0]
            if key.data == "cot":
                bridge.cot(data, origin)
            elif key.data == "crsf":
                crsf_buffer.extend(data)
                read_crsf(crsf_buffer, bridge)
            else:
                if origin not in parsers and len(parsers) >= 32:
                    continue
                if origin not in parsers:
                    parsers[origin] = mav_parser()
                for msg in parsers[origin].parse_buffer(data) or ():
                    bridge.mav(msg, origin)
        if time.monotonic() >= next_send:
            for snapshot in bridge.snapshots():
                relay.write(binascii.hexlify(snapshot) + b"\n")
            # Space larger catalogs out so a burst fits the UART and radio.
            next_send = time.monotonic() + max(0.2, len(bridge.sources) / 100)


if __name__ == "__main__":
    main()
