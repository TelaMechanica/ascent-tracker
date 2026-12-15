from functools import reduce
import io
from operator import xor
import struct
import unittest

from ascent_rf_qos import MAX_19_2_17_GROUND_SHA256, decode_max_periodic, iter_capture, iter_timed_capture


def frame(sequence, body):
    metadata = struct.pack("<BBBH", sequence, 1, 0, len(body))
    checksum = reduce(xor, metadata + bytes(body), 0)
    return b"\x8e\x25" + bytes([checksum]) + metadata + bytes(body)


class MaxGroundQosTest(unittest.TestCase):
    def setUp(self):
        self.record = bytearray(301)
        self.record[0] = 1
        struct.pack_into("<iii", self.record, 1, 2, 7, 1)
        struct.pack_into("<i", self.record, 1 + 84, 26)
        struct.pack_into("<i", self.record, 1 + 128, 11)
        self.record[1 + 136] = 3
        struct.pack_into("<I", self.record, 1 + 176, 215)
        struct.pack_into("<ii", self.record, 1 + 0x44, 103, 104)
        struct.pack_into("<iiii", self.record, 1 + 0x68, -125, 77, 19, 35)
        struct.pack_into("<II", self.record, 1 + 0xC8, 5725000, 5825000)
        self.kwargs = dict(ground_sha256=MAX_19_2_17_GROUND_SHA256)

    def test_ground_values_and_sky_transmit_frequency(self):
        qos = decode_max_periodic(self.record, **self.kwargs)
        self.assertEqual(qos.display_link_state_raw, 2)
        self.assertEqual(qos.baseband_connected_raw, 1)
        self.assertEqual(qos.sky_power_indication_raw, 26)
        self.assertEqual(qos.ground_power_indication_raw, 11)
        self.assertEqual(qos.ground_rx_bandwidth_raw, 3)
        self.assertEqual(qos.producer_elapsed_ms, 215)
        self.assertEqual(qos.ground_snr_display_raw, -125)
        self.assertEqual((qos.ground_agc_a_raw, qos.ground_agc_b_raw), (19, 35))
        self.assertEqual((qos.ground_tx_frequency_khz, qos.sky_tx_frequency_khz), (5725000, 5825000))

    def test_refuses_unknown_identity_type_and_size(self):
        with self.assertRaises(ValueError):
            decode_max_periodic(self.record, ground_sha256="unknown")
        with self.assertRaises(ValueError):
            decode_max_periodic(self.record[:-1], **self.kwargs)
        self.record[0] = 2
        with self.assertRaises(ValueError):
            decode_max_periodic(self.record, **self.kwargs)

    def test_capture_tracks_sequence_and_rejects_truncation_and_bad_checksum(self):
        first = frame(255, self.record)
        second = frame(0, self.record)
        rows = iter_capture(io.BytesIO(first + second + b"\x8e"), **self.kwargs)
        self.assertIsNone(next(rows)["sequence_delta"])
        self.assertEqual(next(rows)["sequence_delta"], 1)
        with self.assertRaisesRegex(ValueError, "header"):
            next(rows)
        with self.assertRaisesRegex(ValueError, "checksum"):
            next(iter_capture(io.BytesIO(first[:-1] + b"\x01"), **self.kwargs))
        with self.assertRaisesRegex(ValueError, "Truncated"):
            next(iter_capture(io.BytesIO(first[:-1]), **self.kwargs))

    def test_timed_capture_handles_reordering_and_retransmission(self):
        first = frame(1, self.record)
        second = frame(2, self.record)
        packets = ((1, 80, first[79:]), (2, 310, second), (3, 1, first[:79]), (4, 1, first))
        lines = [f"{at}\t{sequence}\t{data.hex()}" for at, sequence, data in packets]
        rows = list(iter_timed_capture(lines, **self.kwargs))
        self.assertEqual([row["received_at_unix_s"] for row in rows], ["3", "3"])
        self.assertEqual([row["sequence"] for row in rows], [1, 2])

    def test_timed_capture_rejects_gap_and_conflicting_overlap(self):
        data = frame(1, self.record)
        first = f"1\t1\t{data.hex()}"
        for line, message in (("2\t311\t00", "gap"), ("2\t2\t00", "conflicting")):
            with self.assertRaisesRegex(ValueError, message):
                list(iter_timed_capture([first, line], **self.kwargs))

    def test_timed_capture_trims_only_partial_edges(self):
        packet = frame(1, self.record)
        prefixes = b"suffix" + packet + b"\x8e"
        lines = [f"1\t1\t{prefixes.hex()}"]
        [row] = list(iter_timed_capture(lines, trim_edges=True, **self.kwargs))
        self.assertEqual(row["sequence"], 1)
        bad = packet + b"wrong header" + packet
        with self.assertRaisesRegex(ValueError, "after synchronization"):
            list(iter_timed_capture([f"1\t1\t{bad.hex()}"], trim_edges=True, **self.kwargs))
