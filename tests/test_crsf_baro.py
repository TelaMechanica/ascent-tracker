import struct
from unittest.mock import patch
from bridge import WIRE, crc8, mav_parser
from receiver_ingress import Ingress


def frame(kind, data, corrupt=False):
    payload=bytes([kind])+data
    return bytes([0xc8,len(payload)+1])+payload+bytes([crc8(payload) ^ int(corrupt)])


def gps(lat=10000000):
    return frame(2,struct.pack('>iiHHHB',lat,20000000,0,0,1110,7))


def baro(packed=10000, extra=b'\x00', corrupt=False):
    return frame(9,struct.pack('>H',packed)+extra,corrupt)


def record(frame, at=10000):
    return b'TRACKER_TAP %d ' % at + frame.hex().encode()


def rows(ingress):
    return [mav_parser().parse_buffer(row[5][:row[4]]) for row in map(WIRE.unpack, ingress.snapshots())]


def test_valid_pair_changes_and_both_encodings():
    x=Ingress(123,None,False)
    with patch('bridge.time.monotonic',return_value=10), patch('receiver_ingress.time.monotonic',return_value=10):
        x.tap_record(record(baro(10005))); x.tap_record(record(gps()))
        gpsmsg,pos=rows(x)[0]; assert (gpsmsg.alt,gpsmsg.fix_type,pos.relative_alt)==(123500,0,500)
        x.tap_record(record(gps(11000000))); x.tap_record(record(baro(0x800c)))
        gpsmsg,pos=rows(x)[0]; assert (gpsmsg.lat,gpsmsg.alt,pos.relative_alt)==(11000000,135000,12000)
        x.positions.home=200; x.tap_record(record(baro(9990)))
        gpsmsg,pos=rows(x)[0]; assert (gpsmsg.alt,pos.relative_alt)==(199000,-1000)


def test_source_isolation_and_tap_reset():
    x=Ingress(100,None,False)
    with patch('bridge.time.monotonic',return_value=10), patch('receiver_ingress.time.monotonic',return_value=10):
        x.crsf_input(gps(),'udp/a','one'); x.crsf_input(baro(),'udp/b','two')
        assert all(len(row)==1 for row in rows(x))
        x.tap_record(record(gps())); x.tap_record(record(baro())); assert any(len(row)==2 for row in rows(x))
        x.tap_record(b'TRACKER_TAP_RESET'); x.tap_record(record(gps()))
        assert all(len(row)==1 for row in rows(x))


def test_age_crc_length_sentinel_and_msl():
    x=Ingress(100,None,False)
    with patch('bridge.time.monotonic',return_value=10), patch('receiver_ingress.time.monotonic',return_value=10):
        for f in (baro(corrupt=True),baro(extra=b''),baro(extra=b'\0\0'),baro(0xffff)):
            x.tap_record(b'TRACKER_TAP_RESET'); x.tap_record(record(gps())); x.tap_record(record(f))
            assert all(len(row)==1 for row in rows(x))
        x.tap_record(record(baro())); assert len(rows(x)[0])==2
        x.tap_record(record(baro(0xffff))); assert all(len(row)==1 for row in rows(x))
    with patch('bridge.time.monotonic',return_value=11.1), patch('receiver_ingress.time.monotonic',return_value=11.1):
        x.tap_record(record(baro(),11100)); assert all(len(row)==1 for row in rows(x))
    y=Ingress(10,None,True)
    with patch('bridge.time.monotonic',return_value=10), patch('receiver_ingress.time.monotonic',return_value=10):
        y.tap_record(record(gps())); y.tap_record(record(baro(10200)))
        gpsmsg,pos=rows(y)[0]; assert (gpsmsg.alt,pos.relative_alt)==(110000,100000)


def test_zero_pair_rejected_but_single_zero_is_valid():
    x=Ingress(100,None,False)
    with patch('bridge.time.monotonic',return_value=10), patch('receiver_ingress.time.monotonic',return_value=10):
        x.tap_record(record(baro()))
        x.tap_record(record(frame(2,struct.pack('>iiHHHB',0,0,0,0,1000,7))))
        assert all(len(row)==1 for row in rows(x))
        x.tap_record(record(frame(2,struct.pack('>iiHHHB',0,20000000,0,0,1000,7))))
        assert len(rows(x)[0])==2
