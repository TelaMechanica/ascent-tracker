from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest

from widget_server import run_build


class BuildShutdownTests(unittest.TestCase):
    def test_completed_tool_returns_the_receipt(self):
        self.assertEqual(run_build([sys.executable, '-c', 'print("{}")'], Event()), {})

    def test_deadline_kills_a_hung_tool(self):
        start = monotonic()
        with self.assertRaises(TimeoutError):
            run_build([sys.executable, '-c', 'import time; time.sleep(60)'],
                      Event(), timeout=0.1)
        self.assertLess(monotonic() - start, 8)

    def test_closing_stops_an_active_build(self):
        with TemporaryDirectory() as directory:
            marker = Path(directory) / 'started'
            escaped = Path(directory) / 'escaped'
            closing = Event()
            outcomes = []

            def build():
                try:
                    run_build([sys.executable, '-c',
                               'import subprocess,sys; '
                               'subprocess.run([sys.executable, "-c", sys.argv[1], *sys.argv[2:]])',
                               'from pathlib import Path; import sys,time; '
                               'Path(sys.argv[1]).touch(); time.sleep(2); Path(sys.argv[2]).touch()',
                               str(marker), str(escaped)], closing, timeout=10)
                except (TimeoutError, subprocess.SubprocessError) as error:
                    outcomes.append(error)

            thread = Thread(target=build)
            thread.start()
            try:
                deadline = monotonic() + 3
                while not marker.exists() and monotonic() < deadline:
                    sleep(0.01)
                self.assertTrue(marker.exists())
            finally:
                closing.set()
                thread.join(8)
            self.assertFalse(thread.is_alive())
            self.assertIsInstance(outcomes[0], TimeoutError)
            sleep(2)
            self.assertFalse(escaped.exists(), 'a stopped build left a compiler child running')
