"""Decode identity and expiry from a TAK Protocol v1 mesh datagram."""
from datetime import datetime, timezone
from io import BytesIO
import struct
import xml.etree.ElementTree as ET

from cot_xml import parse_cot_xml


def read_varint(stream):
    value = 0
    for shift in range(0, 70, 7):
        byte = stream.read(1)
        if not byte or (shift == 63 and byte[0] > 1):
            raise ValueError("Invalid protobuf varint")
        value |= (byte[0] & 127) << shift
        if byte[0] < 128:
            return value
    raise ValueError("Invalid protobuf varint")


def fields(payload):
    stream = BytesIO(payload)
    result = {}
    while stream.tell() < len(payload):
        tag = read_varint(stream)
        number, wire = divmod(tag, 8)
        if not 0 < number < (1 << 29):
            raise ValueError("Invalid protobuf field")
        if wire == 0:
            value = read_varint(stream)
        else:
            if wire == 2:
                length = read_varint(stream)
            elif wire in (1, 5):
                length = 8 if wire == 1 else 4
            else:
                raise ValueError("Unsupported protobuf wire type")
            if length > len(payload) - stream.tell():
                raise ValueError("Truncated protobuf field")
            value = stream.read(length)
        result[number] = value
    return result


def mesh_report(data, *, now=None, future_tolerance=5.0):
    if not data.startswith(b'\xbf\x01\xbf'):
        raise ValueError("Unknown TAK mesh framing")
    event = fields(fields(data[3:])[2])
    uid = event[5].decode('utf-8')
    expiry_ms = event[8]
    detail = fields(event.get(15, b''))
    contact = fields(detail.get(2, b''))
    callsign = contact.get(2, b'').decode('utf-8').strip()
    if not callsign and detail.get(1):
        # ATAK can carry the contact as an XML fragment instead of a submessage.
        try:
            xml = parse_cot_xml(detail[1], detail_fragment=True)
        except (ET.ParseError, ValueError):
            pass
        else:
            entry = xml.find('.//contact')
            if entry is not None:
                callsign = entry.get('callsign', '').strip()
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    for field in (6, 7):
        stamp = event.get(field)
        if stamp is not None and (not isinstance(stamp, int) or stamp / 1000 > now + future_tolerance):
            raise ValueError('TAK event timestamp is in the future')
    ttl = expiry_ms / 1000 - now
    coordinates = None
    point = [event.get(number) for number in (10, 11, 12)]
    if all(isinstance(value, bytes) and len(value) == 8 for value in point):
        coordinates = tuple(struct.unpack('<d', value)[0] for value in point)
    return uid, callsign, ttl, coordinates


def mesh_identity(data):
    uid, callsign, ttl, _ = mesh_report(data)
    return uid, callsign, ttl
