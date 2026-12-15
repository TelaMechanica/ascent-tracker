"""Exercise aircraft stream framing through the production Tracker decoders."""
import struct
import unittest
from unittest.mock import patch

from bridge import WIRE, crc8, mav_parser, mavlink
from receiver_ingress import Ingress


def record(data, milliseconds=10000):
    return b'TRACKER_TAP %d ' % milliseconds + data.hex().encode()


def crsf(lat=10000000, altitude=1110):
    payload = bytes([2]) + struct.pack('>iiHHHB', lat, 20000000, 0, 0, altitude, 7)
    return bytes([0xc8, len(payload) + 1]) + payload + bytes([crc8(payload)])


def decoded(ingress):
    return [mav_parser().parse_buffer(row[5][:row[4]])
            for row in map(WIRE.unpack, ingress.snapshots())]


def check_crsf_stream_split_and_explicit_msl_datum():
    frame = crsf()
    ingress = Ingress(10, -30, True)
    with patch('bridge.time.monotonic', return_value=10), patch('receiver_ingress.time.monotonic', return_value=10):
        ingress.tap_record(record(frame[:7]))
        assert not list(ingress.snapshots())
        ingress.tap_record(record(frame[7:]))
        [gps, position] = decoded(ingress)[0]
        assert (gps.lat, gps.lon, gps.alt, position.relative_alt) == (10000000, 20000000, 110000, 100000)

    # Without an established CRSF datum, show the source but no position.
    unknown = Ingress(10, -30, False)
    with patch('bridge.time.monotonic', return_value=10), patch('receiver_ingress.time.monotonic', return_value=10):
        unknown.tap_record(record(frame))
        assert decoded(unknown)[0][0].get_type() == 'HEARTBEAT'


def check_mavlink_decode_and_reset_withdraws_old_position_and_partial_frame():
    encoder = mavlink.MAVLink(None, srcSystem=7, srcComponent=1)
    frame = mavlink.MAVLink_global_position_int_message(
        1, 10000000, 20000000, 20000, 10000, 0, 0, 0, 65535).pack(encoder)
    ingress = Ingress(10, 0, True)
    with patch('bridge.time.monotonic', return_value=10), patch('receiver_ingress.time.monotonic', return_value=10):
        ingress.tap_record(record(frame))
        assert decoded(ingress)[0][1].relative_alt == 10000
        ingress.tap_record(record(frame[:8]))
        ingress.tap_record(b'TRACKER_TAP_RESET')
        ingress.tap_record(record(frame[8:]))
        assert not list(ingress.snapshots())
        ingress.tap_record(record(frame))
        assert decoded(ingress)[0][1].relative_alt == 10000


def check_delayed_tap_data_is_discarded_and_cannot_refresh_position():
    ingress = Ingress(10, 0, True)
    with patch('bridge.time.monotonic', return_value=10), patch('receiver_ingress.time.monotonic', return_value=10):
        ingress.tap_record(record(crsf()))
        assert list(ingress.snapshots())
        ingress.tap_record(record(crsf(), milliseconds=9000))
        assert not list(ingress.snapshots())


def check_unknown_mavlink_shaped_bytes_inside_valid_crsf_are_ignored():
    # Valid CRSF GPS envelope with an unknown MAVLink-looking sequence. The
    # unknown frame has deliberately bogus MAVLink CRC bytes.
    unknown = bytes([0xfe, 0, 0, 7, 1, 255, 0, 0])
    payload = bytes([2]) + unknown + bytes(7)
    frame = bytes([0xc8, len(payload) + 1]) + payload + bytes([crc8(payload)])
    parser = mav_parser()
    messages = [m for m in parser.parse_buffer(frame) or () if m.get_type() != 'BAD_DATA']
    assert [m.get_type() for m in messages] == ['UNKNOWN_255']
    assert (messages[0].get_srcSystem(), messages[0].get_srcComponent()) == (0, 0)
    ingress = Ingress(10, None, True)
    with patch('bridge.time.monotonic', return_value=10), patch('receiver_ingress.time.monotonic', return_value=10):
        ingress.tap_record(record(frame))
        assert {key[0] for key in ingress.sources} == {'crsf'}


def check_known_mavlink_crc_is_enforced_and_valid_frame_survives():
    encoder = mavlink.MAVLink(None, srcSystem=7, srcComponent=1)
    frame = mavlink.MAVLink_heartbeat_message(0, 0, 0, 0, 0, 3).pack(encoder)
    corrupt = frame[:-1] + bytes([frame[-1] ^ 1])
    ingress = Ingress(10, None, True)
    with patch('bridge.time.monotonic', return_value=10), patch('receiver_ingress.time.monotonic', return_value=10):
        ingress.tap_record(record(corrupt))
        assert not ingress.sources
        ingress.tap_record(record(frame))
        assert len(ingress.sources) == 1
        assert next(iter(ingress.sources))[0] == 'mav'


def check_known_mavlink_v2_and_zero_source_remain_supported():
    from pymavlink.dialects.v20 import common as mavlink_v2
    encoder = mavlink_v2.MAVLink(None, srcSystem=0, srcComponent=0)
    frame = mavlink_v2.MAVLink_heartbeat_message(0, 0, 0, 0, 0, 3).pack(encoder)
    ingress = Ingress(10, None, True)
    with patch('bridge.time.monotonic', return_value=10), patch('receiver_ingress.time.monotonic', return_value=10):
        ingress.tap_record(record(frame))
        assert [value[2] for value in ingress.sources.values()] == ['MAV 0/0']


def check_unknown_mavlink_on_udp_is_not_a_source():
    ingress = Ingress(10, None, True)
    unknown = bytes([0xfe, 0, 0, 7, 1, 255, 0, 0])
    with patch('bridge.time.monotonic', return_value=10), patch('receiver_ingress.time.monotonic', return_value=10):
        ingress.datagram(b'14550 1 192.0.2.1:14550 ' + unknown.hex().encode())
        assert not ingress.sources


class SharedTapTest(unittest.TestCase):
    def test_crsf_stream_split_and_explicit_msl_datum(self):
        check_crsf_stream_split_and_explicit_msl_datum()

    def test_mavlink_decode_and_reset(self):
        check_mavlink_decode_and_reset_withdraws_old_position_and_partial_frame()

    def test_delayed_data_is_discarded(self):
        check_delayed_tap_data_is_discarded_and_cannot_refresh_position()

    def test_unknown_mavlink_shaped_bytes_inside_valid_crsf_are_ignored(self):
        check_unknown_mavlink_shaped_bytes_inside_valid_crsf_are_ignored()

    def test_known_mavlink_crc_is_enforced_and_valid_frame_survives(self):
        check_known_mavlink_crc_is_enforced_and_valid_frame_survives()

    def test_known_mavlink_v2_and_zero_source_remain_supported(self):
        check_known_mavlink_v2_and_zero_source_remain_supported()

    def test_unknown_mavlink_on_udp_is_not_a_source(self):
        check_unknown_mavlink_on_udp_is_not_a_source()
