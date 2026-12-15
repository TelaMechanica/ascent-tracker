from functools import reduce
from io import BytesIO
from operator import xor
import socket
import struct
from threading import Thread
import unittest
from unittest.mock import patch

import max_rf_rpc

from max_rf_rpc import DEBUG_RF, STATUS, capture_observation, read_reply


class MaxRfRpcTest(unittest.TestCase):
    def test_fixed_reply_correlation(self):
        header = bytearray(STATUS[:18])
        header[1:5] = (300).to_bytes(4, "little")
        header[9:13] = (2126).to_bytes(4, "big")
        header[17] = reduce(xor, header[:17], 0xFF)
        reply = bytes(header) + bytes(300) + b"\xbb"
        self.assertEqual(read_reply(BytesIO(reply).read, STATUS, 300), bytes(300))
        with self.assertRaisesRegex(ValueError, "header"):
            read_reply(BytesIO(reply).read, DEBUG_RF, 300)
        with self.assertRaisesRegex(ValueError, "trailer"):
            read_reply(BytesIO(reply[:-1]).read, STATUS, 300)

    def test_bracketed_observation_requires_same_linked_peer(self):
        status = bytearray(300)
        status[6:10] = b"here"
        status[252] = 2
        status[254:258] = b"peer"
        rf = bytearray(216)
        struct.pack_into("<HHHBBBBB", rf, 0, 201, 0, 0, 22, 23, 1, 15, 11)
        struct.pack_into("<HHHBBBBB", rf, 76, 1661, 0, 0, 46, 53, 5, 15, 34)
        struct.pack_into("<IB", rf, 12, 5800000, 3)
        struct.pack_into("<IB", rf, 88, 5820000, 5)
        replies = iter((status, rf, status))
        result = capture_observation(lambda *_: next(replies))
        self.assertEqual(result["ground"].snr_raw, 201)
        self.assertEqual(result["peer"].gain_b_raw, 53)
        self.assertEqual(result["ground"].tx_frequency_khz, 5800000)
        self.assertEqual(result["peer"].tx_frequency_khz, 5820000)
        self.assertEqual(result["ground"].rx_bandwidth_raw, 3)
        for changed in (bytes(300), status[:254] + b"next" + status[258:]):
            replies = iter((status, rf, changed))
            with self.assertRaisesRegex(ValueError, "bracketed"):
                capture_observation(lambda *_: next(replies))

    def test_complete_rpc_observation_over_fragmented_tcp(self):
        status = bytearray(300)
        status[6:10], status[252], status[254:258] = b"here", 2, b"peer"
        payload = bytearray(216)
        struct.pack_into("<H", payload, 0, 123)
        received = []
        errors = []
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.settimeout(1.25)
            listener.listen()

            def serve():
                try:
                    for request, body in ((STATUS, status), (DEBUG_RF, payload), (STATUS, status)):
                        connection, _ = listener.accept()
                        with connection, connection.makefile("rb") as reader:
                            connection.settimeout(1.25)
                            received.append(reader.read(len(request)))
                            header = bytearray(request[:18])
                            header[1:5] = len(body).to_bytes(4, "little")
                            header[17] = reduce(xor, header[:17], 0xFF)
                            for part in (header[:6], header[6:], body[:17], body[17:], b"\xbb"):
                                connection.sendall(part)
                except OSError as error:
                    errors.append(error)

            server = Thread(target=serve)
            server.start()
            try:
                with patch.object(max_rf_rpc, "GROUND_PORT", listener.getsockname()[1]):
                    result = capture_observation()
            finally:
                server.join()
        self.assertFalse(errors)
        self.assertEqual(received, [STATUS, DEBUG_RF, STATUS])
        self.assertEqual(result["ground"].snr_raw, 123)
        self.assertLessEqual(result["rf_request_started_monotonic_ns"],
                             result["rf_reply_received_monotonic_ns"])
        self.assertIn("rf_reply_received_unix_ns", result)
