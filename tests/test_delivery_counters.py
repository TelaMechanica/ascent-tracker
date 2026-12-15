"""Check which complete snapshots the receiver pipe accepted."""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from bridge import WIRE, mav_parser
from receiver_ingress import Ingress
from widget_status import WidgetStatus, read_status


class ShortPipe(BytesIO):
    def write(self, data):
        return super().write(data[:7])


class BrokenFlush(ShortPipe):
    def flush(self):
        raise BrokenPipeError


def fixture():
    ingress = Ingress(10, 0, False)
    ingress.source(('crsf', 'fixture'), 'fixture')
    key = ('cot', 'fixture')
    source_id = ingress.source(key, 'fixture')
    ingress.positions.cot_position(key, 'fixture', 3, 0, 0, 25)
    ingress.align_position(key, source_id, 'fixture')
    return ingress


class DeliveryCountersTest(unittest.TestCase):
    def test_counts_only_complete_heartbeat_and_position_snapshots(self):
        ingress = fixture()
        list(ingress.snapshots())
        ingress.write_snapshots(None)
        self.assertEqual(sum(sum(group.values()) for group in ingress.pipe_counts.values()), 0)
        stream = ShortPipe()
        ingress.write_snapshots(stream)
        frames = stream.getvalue()
        self.assertEqual(len(frames), 2 * WIRE.size)
        messages = []
        for _, _, _, _, size, payload in WIRE.iter_unpack(frames):
            messages.append([msg.get_type() for msg in mav_parser().parse_buffer(payload[:size])])
        self.assertEqual(messages, [['HEARTBEAT'], ['GPS_RAW_INT', 'GLOBAL_POSITION_INT']])
        self.assertEqual(ingress.pipe_counts, {
            'position': {'cot': 1, 'crsf': 0, 'mav': 0},
            'heartbeat': {'cot': 0, 'crsf': 1, 'mav': 0},
        })
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'status.json'
            status = WidgetStatus(path)
            status.publish(time.monotonic())
            self.assertNotIn('ingress_pipe_snapshots', read_status(path))
            status.publish(time.monotonic(), pipe_counts=ingress.pipe_counts)
            self.assertEqual(read_status(path)['ingress_pipe_snapshots'], ingress.pipe_counts)

    def test_failed_flush_and_zero_progress_are_not_counted(self):
        class ClosedPipe:
            def write(self, data):
                return 0

        for stream in (BrokenFlush(), ClosedPipe()):
            with self.subTest(stream=type(stream).__name__):
                ingress = fixture()
                with self.assertRaises(OSError):
                    ingress.write_snapshots(stream)
                self.assertEqual(sum(sum(group.values()) for group in ingress.pipe_counts.values()), 0)
