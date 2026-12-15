"""Read-only decoder for complete type-1 records from the stock MAX producer."""
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from io import BytesIO
from functools import reduce
from operator import xor
import struct

MAX_19_2_17_GROUND_SHA256 = (
    "3168957c0e259f4fe6ccc68c0752bef431c4a5e79e123252966bf0014ba71db0"
)
RECORD_SIZE = 301


@dataclass(frozen=True)
class GroundQos:
    display_link_state_raw: int
    baseband_connected_raw: int
    ground_snr_display_raw: int
    ground_agc_a_raw: int
    ground_agc_b_raw: int
    ground_tx_frequency_khz: int
    sky_tx_frequency_khz: int
    sky_power_indication_raw: int
    ground_power_indication_raw: int
    ground_rx_bandwidth_raw: int
    producer_elapsed_ms: int


def decode_max_periodic(record: bytes, *, ground_sha256: str) -> GroundQos:
    """Decode the pinned producer body, after removing its outer IPC framing.

    The supplied identity must come from the binary that produced the capture.
    Receipt time, peer identity and measurement validity are separate evidence.
    """
    if ground_sha256 != MAX_19_2_17_GROUND_SHA256:
        raise ValueError("Unsupported MAX Ground producer")
    if len(record) != RECORD_SIZE or record[0] != 1:
        raise ValueError("Expected one complete 301-byte type-1 record")
    snr, _, gain_a, gain_b = struct.unpack_from("<iiii", record, 1 + 0x68)
    ground_tx, sky_tx = struct.unpack_from("<II", record, 1 + 0xC8)
    link_state, = struct.unpack_from("<I", record, 1)
    connected, = struct.unpack_from("<i", record, 1 + 8)
    sky_power, = struct.unpack_from("<i", record, 1 + 84)
    ground_power, = struct.unpack_from("<i", record, 1 + 128)
    elapsed, = struct.unpack_from("<I", record, 1 + 176)
    return GroundQos(link_state, connected, snr, gain_a, gain_b, ground_tx, sky_tx,
                     sky_power, ground_power, record[1 + 136], elapsed)


def iter_capture(source, *, ground_sha256):
    """Yield raw observations from a reassembled Ground-to-UI TCP stream."""
    if ground_sha256 != MAX_19_2_17_GROUND_SHA256:
        raise ValueError("Unsupported MAX Ground producer")
    previous_sequence = None
    while header := source.read(8):
        if len(header) != 8 or header[:2] != b"\x8e\x25":
            raise ValueError("Invalid or incomplete Ground IPC header")
        length = int.from_bytes(header[6:8], "little")
        body = source.read(length)
        if len(body) != length:
            raise ValueError("Truncated Ground IPC body")
        if reduce(xor, body, reduce(xor, header[3:], 0)) != header[2]:
            raise ValueError("Ground IPC checksum mismatch")
        sequence = header[3]
        delta = None if previous_sequence is None else (sequence - previous_sequence) % 256
        previous_sequence = sequence
        if header[4] == 1 and header[5] == 0 and body[:1] == b"\x01":
            yield dict(sequence=sequence, sequence_delta=delta,
                       **asdict(decode_max_periodic(body, ground_sha256=ground_sha256)))


def iter_timed_capture(lines, *, ground_sha256, trim_edges=False):
    """Read one TCP direction exported as timestamp, relative sequence and payload.

    Timestamp each record when its full byte prefix was first observable in the
    capture. TCP capture time is independent of baseband sample generation time.
    """
    segments = []
    for line in lines:
        time_text, seq_text, hex_payload = line.rstrip("\n").split("\t")
        try:
            captured_at = Decimal(time_text)
        except InvalidOperation as error:
            raise ValueError("Invalid packet capture timestamp") from error
        if not captured_at.is_finite() or captured_at < 0:
            raise ValueError("Invalid packet capture timestamp")
        payload = bytes.fromhex(hex_payload.replace(":", ""))
        if payload:
            segments.append((int(seq_text), captured_at, payload))
    if not segments:
        raise ValueError("Capture contains no TCP payload")
    segments.sort(key=lambda segment: (segment[1], segment[0]))
    start = min(segment[0] for segment in segments)
    ordered = sorted(segments, key=lambda segment: segment[0])
    stream = bytearray()
    for sequence, _, payload in ordered:
        offset = sequence - start
        if offset > len(stream):
            raise ValueError("TCP capture has a sequence gap")
        overlap = min(len(stream) - offset, len(payload))
        if stream[offset:offset + overlap] != payload[:overlap]:
            raise ValueError("TCP capture contains conflicting retransmissions")
        if overlap < len(payload):
            stream.extend(payload[overlap:])

    source = BytesIO(stream)
    if trim_edges:
        framing = b"\x8e\x25"
        offset = stream.find(framing)
        while offset >= 0:
            header = stream[offset:offset + 8]
            end = offset + 8 + RECORD_SIZE
            if (end <= len(stream) and header[4:8] == b"\x01\x00\x2d\x01"
                    and stream[offset + 8] == 1
                    and reduce(xor, stream[offset + 3:end], 0) == header[2]):
                break
            offset = stream.find(framing, offset + 1)
        if offset < 0:
            raise ValueError("Capture contains no complete MAX RF frame")
        # Once synchronized, retain every complete frame and let the strict
        # decoder reject any interior corruption.
        cursor = offset
        while cursor + 8 <= len(stream):
            if stream[cursor:cursor + 2] != framing:
                raise ValueError("Invalid Ground IPC header after synchronization")
            end = cursor + 8 + int.from_bytes(stream[cursor + 6:cursor + 8], "little")
            if end > len(stream):
                break
            cursor = end
        source.truncate(cursor)
        source.seek(offset)
    # Advance the contiguous byte prefix in capture order, including reordered
    # segments that filled gaps. A retransmit cannot move an earlier timestamp.
    ranges = {}
    available = 0
    packets = iter(segments)
    for observation in iter_capture(source, ground_sha256=ground_sha256):
        while available < source.tell():
            sequence, captured_at, payload = next(packets)
            offset = sequence - start
            ranges[offset] = max(ranges.get(offset, 0), offset + len(payload))
            for left in sorted(ranges):
                if left > available:
                    break
                available = max(available, ranges.pop(left))
        yield dict(received_at_unix_s=str(captured_at), **observation)
