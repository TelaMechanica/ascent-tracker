"""Offline checks for Tracker's source view and the feed it displays."""
from datetime import datetime, timedelta, timezone
import json
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Thread
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from widget_server import TrackerHandler
from widget_status import WidgetStatus, read_status


class WidgetStatusTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'tracker-status.json'

    def test_uid_refresh_and_row_expiry(self):
        status = WidgetStatus(self.path)
        status.observe(42, 'CoT Fixture', 'cot', 10)
        status.observe(42, 'CoT Fixture', 'cot', 71)
        with patch('widget_status.time.time', return_value=1000):
            status.publish(160)
        observation = read_status(self.path, now=1000)
        self.assertEqual(observation['state'], 'observed')
        [source] = observation['sources']
        self.assertEqual(source['last_seen_seconds'], 89)
        self.assertEqual(read_status(self.path, now=1001)['sources'], [])

    def test_current_empty_feed_and_stopped_feed_are_distinct(self):
        self.assertEqual(read_status(self.path, now=1000)['state'], 'unavailable')
        with patch('widget_status.time.time', return_value=1000):
            WidgetStatus(self.path).publish(1)
        self.assertEqual(read_status(self.path, now=1000)['state'], 'observed')
        self.assertEqual(read_status(self.path, now=1006)['state'], 'stale')

    def test_widget_serves_named_source_and_refuses_unexpected_host(self):
        status = WidgetStatus(self.path)
        now = time.monotonic()
        status.observe(42, 'CoT Fixture', 'cot', now)
        status.publish(now)
        with ThreadingHTTPServer(('127.0.0.1', 0), TrackerHandler) as server:
            server.status_file = self.path
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = f'http://127.0.0.1:{server.server_port}/'
            try:
                with urlopen(url, timeout=3) as response:
                    self.assertIn(b'<title>Tracker</title>', response.read())
                with urlopen(url + 'status', timeout=3) as response:
                    self.assertEqual(json.load(response)['sources'][0]['name'], 'CoT Fixture')
                request = Request(url + 'status', headers={'Host': 'example.com'})
                with self.assertRaises(HTTPError) as refused:
                    urlopen(request, timeout=3)
                self.assertEqual(refused.exception.code, 400)
                refused.exception.close()
            finally:
                server.shutdown()
                thread.join()

    def test_build_uses_only_fixed_host_configuration_and_never_flashes(self):
        calls = []
        with ThreadingHTTPServer(('127.0.0.1', 0), TrackerHandler) as server:
            with self.subTest('disabled by default'):
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                base = f'http://127.0.0.1:{server.server_port}'

                def request(origin=base, values=None):
                    fields = {} if values is None else values
                    return urlopen(Request(base + '/aat/build', json.dumps(fields).encode(),
                                           {'Origin': origin, 'Content-Type': 'application/json'}),
                                   timeout=3)

                try:
                    with urlopen(base + '/aat/build', timeout=3) as response:
                        self.assertFalse(json.load(response)['available'])
                    with self.assertRaises(HTTPError) as refused:
                        request()
                    self.assertEqual(refused.exception.code, 404)
                    refused.exception.close()

                    def build(fields):
                        calls.append(fields)
                        return {'sha256': 'a' * 64, 'flash_authorized': False}

                    server.build = build
                    server.flash_lock = Lock()
                    for origin, values, status in (
                            ('https://example.com', {}, 403),
                            (base, {'path': 'unreviewed'}, 400)):
                        with self.assertRaises(HTTPError) as refused:
                            request(origin, values)
                        self.assertEqual(refused.exception.code, status)
                        refused.exception.close()
                    with server.flash_lock:
                        with self.assertRaises(HTTPError) as refused:
                            request()
                        self.assertEqual(refused.exception.code, 409)
                        refused.exception.close()
                    def timed_out(_fields):
                        raise TimeoutError('Fixture build missed its deadline')

                    server.build = timed_out
                    with self.assertRaises(HTTPError) as failed:
                        request()
                    self.assertEqual(failed.exception.code, 500)
                    failed.exception.close()
                    server.build = build
                    with request() as response:
                        self.assertFalse(json.load(response)['flash_authorized'])
                    self.assertEqual(calls, [{}])
                finally:
                    server.shutdown()
                    thread.join()

    def test_flash_requires_same_origin_and_explicit_host_enablement(self):
        recorded = []
        with ThreadingHTTPServer(('127.0.0.1', 0), TrackerHandler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f'http://127.0.0.1:{server.server_port}'
            fields = {'port': 'COM3', 'model': 'CrowPanel DIE01021S',
                      'address': ':'.join(f'{byte:02x}' for byte in (2, 0, 0, 0, 0, 1))}

            def send(origin=base, values=fields):
                request = Request(base + '/aat/flash', json.dumps(values).encode(),
                                  {'Origin': origin, 'Content-Type': 'application/json'})
                return urlopen(request, timeout=3)

            try:
                with self.assertRaises(HTTPError) as disabled:
                    send()
                self.assertEqual(disabled.exception.code, 404)
                disabled.exception.close()

                def flash(data):
                    recorded.append(data)
                    return {'readback_verified': True}

                server.flash = flash
                server.flash_lock = Lock()
                for origin, values, code in ((base + '.invalid', fields, 403),
                                             (base, {**fields, 'backup': 'path'}, 400)):
                    with self.assertRaises(HTTPError) as refused:
                        send(origin, values)
                    self.assertEqual(refused.exception.code, code)
                    refused.exception.close()
                with send() as response:
                    self.assertTrue(json.load(response)['readback_verified'])
                self.assertEqual(recorded, [fields])
                with server.flash_lock:
                    with self.assertRaises(HTTPError) as busy:
                        send()
                    self.assertEqual(busy.exception.code, 409)
                    busy.exception.close()
                self.assertEqual(recorded, [fields])
            finally:
                server.shutdown()
                thread.join()

    def test_widget_process_stops_when_parent_closes_its_pipe(self):
        server_script = Path(__file__).resolve().parents[1] / 'host/widget_server.py'
        command = [sys.executable, str(server_script), str(self.path), '--parent-pipe']
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True) as child:
            try:
                self.assertTrue(child.stdout.readline().startswith('http://127.0.0.1:'))
                child.stdin.close()
                self.assertEqual(child.wait(timeout=4), 0)
            finally:
                if child.poll() is None:
                    child.kill()

    def test_parent_pipe_shutdown_waits_for_an_active_flash(self):
        host = Path(__file__).resolve().parents[1] / 'host'
        image = self.path.with_name('fixture.bin')
        image.write_bytes(b'fixture')
        approval = self.path.with_name('approved-board.txt')
        address = ':'.join(f'{byte:02x}' for byte in (2, 0, 0, 0, 0, 1))
        approval.write_text(address + '\n')
        marker = self.path.with_name('writing')
        gate = self.path.with_name('finish')
        fixture = """
from hashlib import sha256
from pathlib import Path
import sys
import time
sys.path.insert(0, sys.argv.pop(1))
import aat_flash
import aat_flash_plan
import widget_server
marker, gate = (Path(sys.argv.pop(1)) for _ in range(2))
aat_flash_plan.APPLICATION_IMAGES[sha256(b'fixture').hexdigest()] = 'Test image'
aat_flash.flash_tools = lambda: None
def flash(*args, **kwargs):
    marker.touch()
    for _ in range(200):
        if gate.exists():
            return {'readback_verified': True}
        time.sleep(0.01)
    raise TimeoutError('Flash fixture was not released')
aat_flash.flash_port = flash
widget_server.main()
"""
        command = [sys.executable, '-c', fixture, str(host), str(marker), str(gate),
                   str(self.path), '--parent-pipe', '--aat-application', str(image),
                   '--aat-backups', str(self.path.parent / 'backups'),
                   '--aat-approved-board', str(approval)]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True) as child:
            try:
                url = child.stdout.readline().strip()
                def flash_request(selected):
                    return Request(url + 'aat/flash', json.dumps({
                        'port': 'COM3', 'model': 'CrowPanel DIE01021S', 'address': selected,
                    }).encode(), {'Origin': url.rstrip('/'), 'Content-Type': 'application/json'})

                with self.assertRaises(HTTPError) as refused:
                    urlopen(flash_request(address[:-1] + '2'), timeout=3)
                self.assertEqual(refused.exception.code, 400)
                refused.exception.close()
                self.assertFalse(marker.exists())
                request = flash_request(address)
                from concurrent.futures import ThreadPoolExecutor

                def send():
                    with urlopen(request, timeout=4) as response:
                        return json.load(response)

                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(send)
                    deadline = time.monotonic() + 2
                    while not marker.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(marker.exists())
                    child.stdin.close()
                    with self.assertRaises(subprocess.TimeoutExpired):
                        child.wait(timeout=0.1)
                    gate.touch()
                    self.assertTrue(pending.result(timeout=4)['readback_verified'])
                self.assertEqual(child.wait(timeout=4), 0)
            finally:
                gate.touch()
                if child.poll() is None:
                    child.kill()

    def test_monitor_only_cli_publishes_without_child_input(self):
        repo = Path(__file__).resolve().parents[1]
        expiry = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        packet = (f'<event uid="demo" stale="{expiry}"><detail>'
                  '<contact callsign="Monitor fixture"/></detail></event>').encode()
        record = '6969 5 192.0.2.1:6969 ' + packet.hex()
        producer = ('import pathlib,sys,time; assert sys.stdin.buffer.read(1) == b""; '
                    'time.sleep(0.5); assert not pathlib.Path(sys.argv[2]).exists(); '
                    'print("TRACKER_CAPTURE_READY",flush=True); '
                    'print(sys.argv[1],flush=True)\n'
                    'import json\n'
                    'path = pathlib.Path(sys.argv[2])\n'
                    'deadline = time.monotonic() + 5\n'
                    'while not (path.exists() and json.loads(path.read_bytes()).get("sources")):\n'
                    '    assert time.monotonic() < deadline, "No published source"\n'
                    '    time.sleep(0.05)')
        subprocess.run([sys.executable, '-B', str(repo / 'host/receiver_ingress.py'),
                        '--monitor-only', '--widget-status-json', str(self.path),
                        '--', sys.executable, '-c', producer, record, str(self.path)], check=True, timeout=8)
        [row] = read_status(self.path)['sources']
        self.assertEqual(row['name'], 'Monitor fixture')
        self.assertEqual(row['protocol'], 'cot')
