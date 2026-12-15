from pathlib import Path
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from capture_max_rf import ground_payload


class CapturePacketTest(unittest.TestCase):
    def test_accepted_loopback_direction_and_tcp_options(self):
        packet = bytearray(47)
        packet[0] = 0x45
        struct.pack_into("!H", packet, 2, len(packet))
        packet[9] = 6
        packet[12:20] = bytes([127, 0, 0, 1] * 2)
        struct.pack_into("!HHI", packet, 20, 38000, 2765, 0xFFFFFFFD)
        packet[32] = 0x60  # TCP header includes four option bytes.
        packet[33] = 0x18
        packet[44:] = b"qos"
        self.assertEqual(ground_payload(packet, 38000), (0xFFFFFFFD, b"qos"))
        self.assertIsNone(ground_payload(packet, 38001))
        self.assertIsNone(ground_payload(packet[:-1], 38000))
        packet[16] = 192
        self.assertIsNone(ground_payload(packet, 38000))
