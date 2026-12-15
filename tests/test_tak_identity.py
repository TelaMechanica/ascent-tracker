"""Regression checks for TAK mesh identity through Tracker ingress."""
from io import BytesIO
import struct
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from bridge import WIRE, crc8, mav_parser, mavlink
from receiver_ingress import Ingress
from widget_status import WidgetStatus


def varint(value):
    result = bytearray()
    while value > 127:
        result.append(128 | (value & 127))
        value >>= 7
    result.append(value)
    return bytes(result)


def length_field(number, data):
    return varint(number * 8 + 2) + varint(len(data)) + data


def record(expiry_ms, truncate=False, xml_contact=False, point=None):
    if xml_contact:
        detail = length_field(1, b'<contact callsign="Fixture AP"/>')
    else:
        detail = length_field(2, length_field(2, b'Fixture AP'))
    event = (length_field(5, b'fixture-ap') + varint(8 * 8) + varint(expiry_ms)
             + length_field(15, detail))
    if point is not None:
        for number, value in zip((10, 11, 12), point):
            event += varint(number * 8 + 1) + struct.pack('<d', value)
    data = b'\xbf\x01\xbf' + length_field(2, event)
    if truncate:
        data = data[:-1]
    return b'6969 5 192.0.2.1:6969 ' + data.hex().encode()


class TakIdentityTest(unittest.TestCase):
    def test_titles_follow_the_event_uid_in_status_and_wire_snapshots(self):
        uid = "Fixture-Relay-Equipment-Long-UID"
        expiry = int((time.time() + 60) * 1000)
        iso_expiry = datetime.fromtimestamp(expiry / 1000, timezone.utc).isoformat()

        def event_packet(kind, callsign, with_point):
            if kind == "xml":
                contact = f'<contact callsign="{callsign}"/>' if callsign else ''
                point = '<point lat="1" lon="2" hae="100"/>' if with_point else ''
                return (f'<event uid="{uid}" stale="{iso_expiry}">{point}<detail>'
                        f'{contact}</detail></event>').encode()
            if kind == "binary":
                detail = length_field(2, length_field(2, callsign.encode()))
            else:
                # ATAK can leave the structured Contact empty and send the name
                # in a full XML detail or a fragment alongside other elements.
                detail_xml = f'<contact callsign="{callsign}"/><track speed="0"/>'
                if kind == "full-detail":
                    detail_xml = "<detail>" + detail_xml + "</detail>"
                detail = length_field(2, b'') + length_field(1, detail_xml.encode())
            event = length_field(5, uid.encode()) + varint(8 * 8) + varint(expiry)
            if with_point:
                for number, value in zip((10, 11, 12), (1., 2., 100.)):
                    event += varint(number * 8 + 1) + struct.pack('<d', value)
            return b"\xbf\x01\xbf" + length_field(2, event + length_field(15, detail))

        for with_point in (False, True):
            with self.subTest(with_point=with_point):
                status = WidgetStatus("unused")
                ingress = Ingress(10 if with_point else None, 20, False, status)
                identity = None
                for index, (kind, callsign) in enumerate((
                        ("xml", ""), ("binary", "Bench West"), ("full-detail", "Bench East"),
                        ("fragment", "Relay Three"), ("binary", "  "), ("xml", "Relay Four"))):
                    packet = event_packet(kind, callsign, with_point)
                    ingress.datagram(b"6969 5 192.0.2.1:6969 " + packet.hex().encode())
                    expected = callsign.strip() or uid
                    [row] = status.document(time.monotonic())["sources"]
                    self.assertEqual(row["name"], expected)
                    if identity is None:
                        identity = row["id"]
                    self.assertEqual(row["id"], identity)
                    sink = BytesIO()
                    ingress.write_due_snapshots(sink, time.monotonic() + index * .4)
                    snapshot = WIRE.unpack(sink.getvalue())
                    self.assertEqual(snapshot[1], identity)
                    self.assertEqual(snapshot[3].rstrip(b'\0'), ("CoT " + expected).encode()[:24])
                    messages = mav_parser().parse_buffer(snapshot[5][:snapshot[4]])
                    self.assertEqual(messages[0].get_type(), 'GPS_RAW_INT' if with_point else 'HEARTBEAT')

    def test_only_fresh_complete_event_produces_identity(self):
        now = int(datetime.now(timezone.utc).timestamp() * 1000)
        ingress = Ingress(None, None, False)
        ingress.datagram(record(now - 1000))
        ingress.datagram(record(now + 60000, truncate=True))
        self.assertEqual(list(ingress.snapshots()), [])

        ingress.datagram(record(now + 60000))
        [(version, identity, ttl, label, *_)] = map(WIRE.unpack, ingress.snapshots())
        self.assertEqual(version, 1)
        self.assertNotEqual(identity, 0)
        self.assertEqual(label.rstrip(b'\0'), b'CoT Fixture AP')
        self.assertTrue(0 < ttl <= 3000)

    def test_tak_position_requires_a_datum_and_keeps_identity_and_expiry(self):
        now = int(datetime.now(timezone.utc).timestamp() * 1000)
        ingress = Ingress(10, 12, False)
        ingress.datagram(record(now + 60000, point=(1.0, 2.0, 9999999)))
        [identity] = map(WIRE.unpack, ingress.snapshots())
        self.assertEqual(mav_parser().parse_buffer(identity[5][:identity[4]])[0].get_type(),
                         'HEARTBEAT')

        ingress.datagram(record(now + 2000, point=(1.0, 2.0, 40.0)))
        [position] = map(WIRE.unpack, ingress.snapshots())
        self.assertEqual(position[1], identity[1])
        self.assertTrue(0 < position[2] <= 2000)
        gps, global_position = mav_parser().parse_buffer(position[5][:position[4]])
        self.assertEqual((gps.lat, gps.lon, gps.alt), (10000000, 20000000, 28000))
        self.assertEqual(global_position.relative_alt, 18000)

    def test_xml_detail_names_the_same_uid(self):
        now = int(datetime.now(timezone.utc).timestamp() * 1000)
        ingress = Ingress(None, None, False)
        ingress.datagram(record(now + 60000))
        ingress.datagram(record(now + 60000, xml_contact=True))
        [snapshot] = list(ingress.snapshots())
        self.assertEqual(WIRE.unpack(snapshot)[3].rstrip(b'\0'), b'CoT Fixture AP')

    def test_xml_declaration_cannot_create_a_source(self):
        ingress = Ingress(None, None, False)
        expiry = datetime.fromtimestamp(4102444800, timezone.utc).isoformat()
        xml = (f'<!DOCTYPE event [<!ENTITY name "test">]>'
               f'<event uid="fixture" stale="{expiry}"><detail>'
               '<contact callsign="&name;"/></detail></event>').encode()
        ingress.datagram(b'6969 5 192.0.2.1:6969 ' + xml.hex().encode())
        self.assertEqual(list(ingress.snapshots()), [])

    def test_crsf_position_keeps_the_identity_of_each_interface(self):
        ingress = Ingress(10, None, True)
        for ifindex, alt in ((5, 1110), (6, 1210)):
            payload = bytes([2]) + struct.pack('>iiHHHB', 10000000, 20000000, 0, 0, alt, 7)
            frame = bytes([0xc8, len(payload) + 1]) + payload + bytes([crc8(payload)])
            ingress.datagram(f'9100 {ifindex} 192.0.2.1:9100 '.encode() + frame.hex().encode())
        self.assertEqual(len(ingress.sources), 2)
        self.assertEqual(len(ingress.positions.sources), 2)
        snapshots = [WIRE.unpack(value) for value in ingress.snapshots()]
        self.assertEqual({item[1] for item in snapshots},
                         {item[0] for item in ingress.sources.values()})
        self.assertEqual(len(snapshots), 2)
        heights = set()
        for _, _, _, _, size, data in snapshots:
            gps, position = mav_parser().parse_buffer(data[:size])
            self.assertEqual(gps.get_type(), 'GPS_RAW_INT')
            self.assertEqual(position.get_type(), 'GLOBAL_POSITION_INT')
            heights.add(position.relative_alt)
        self.assertEqual(heights, {100000, 200000})

    def test_mav_position_preserves_only_fresh_measured_satellites(self):
        ingress = Ingress(10, None, False)
        encoder = mavlink.MAVLink(None, srcSystem=7, srcComponent=1)
        prefix = b'14550 5 192.0.2.1:14550 '
        gps = mavlink.MAVLink_gps_raw_int_message(
            1, 3, 10000000, 20000000, 20000, 65535, 65535, 65535, 65535, 12)
        position = mavlink.MAVLink_global_position_int_message(
            1, 10000000, 20000000, 20000, 10000, 0, 0, 0, 65535)
        with patch('bridge.time.monotonic', return_value=10):
            ingress.datagram(prefix + gps.pack(encoder).hex().encode())
        for timestamp, expected in ((11, (3, 12)), (14, (0, 255))):
            with patch('bridge.time.monotonic', return_value=timestamp):
                ingress.datagram(prefix + position.pack(encoder).hex().encode())
                [snapshot] = map(WIRE.unpack, ingress.snapshots())
            reported, _ = mav_parser().parse_buffer(snapshot[5][:snapshot[4]])
            self.assertEqual((reported.fix_type, reported.satellites_visible), expected)

    def test_mav_identity_and_position_keep_one_tracker_row(self):
        ingress = Ingress(10, None, False)
        encoder = mavlink.MAVLink(None, srcSystem=7, srcComponent=1)
        prefix = b'14550 5 192.0.2.1:14550 '
        heartbeat = mavlink.MAVLink_heartbeat_message(0, 0, 0, 0, 0, 3)
        ingress.datagram(prefix + heartbeat.pack(encoder).hex().encode())
        [first] = map(WIRE.unpack, ingress.snapshots())
        position = mavlink.MAVLink_global_position_int_message(
            1, 10000000, 20000000, 20000, 10000, 0, 0, 0, 65535)
        ingress.datagram(prefix + position.pack(encoder).hex().encode())
        [latest] = map(WIRE.unpack, ingress.snapshots())
        self.assertEqual(first[1], latest[1])
        self.assertEqual(first[3], latest[3])
        self.assertGreater(latest[4], first[4])
