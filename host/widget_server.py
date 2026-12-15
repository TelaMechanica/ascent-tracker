"""Serve Tracker on local loopback."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event, Lock, Thread
from time import monotonic
from uuid import uuid4

from widget_status import read_status

ASSET_ROOT = Path(__file__).resolve().parents[1] / 'widget'
ASSETS = {
    '/': ('index.html', 'text/html'),
    '/tracker.css': ('tracker.css', 'text/css'),
    '/tracker.js': ('tracker.js', 'text/javascript'),
}


def run_build(command, closing, *, timeout=1200):
    """Run the offline builder in an owned process group with bounded cleanup."""
    if closing.is_set():
        raise TimeoutError('Tracker is closing')
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True,
                          start_new_session=os.name != 'nt') as child:
        deadline = monotonic() + timeout
        while not closing.is_set():
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            try:
                output, _ = child.communicate(timeout=min(0.25, remaining))
            except subprocess.TimeoutExpired:
                continue
            if child.returncode:
                raise subprocess.CalledProcessError(child.returncode, command)
            return json.loads(output)
        try:
            if os.name == 'nt':
                taskkill = Path(os.environ['SystemRoot']) / 'System32' / 'taskkill.exe'
                subprocess.run([str(taskkill), '/PID', str(child.pid), '/T', '/F'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=5, check=True)
            else:
                os.killpg(child.pid, signal.SIGKILL)
        except (KeyError, OSError, subprocess.SubprocessError):
            if child.poll() is None:
                child.kill()
        raise TimeoutError('Tracker build stopped before completion')


class TrackerHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        authority = f'127.0.0.1:{self.server.server_port}'
        if (self.headers.get('Host') != authority
                or self.headers.get('Origin') != f'http://{authority}'):
            self.send_error(403)
            return
        operations = {'/aat/flash': ('flash', {'port', 'model', 'address'}),
                      '/aat/build': ('build', set())}
        action, required = operations.get(self.path, ('', set()))
        operation = getattr(self.server, action, None)
        if operation is None:
            self.send_error(404)
            return
        if self.headers.get_content_type() != 'application/json':
            self.send_error(415)
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 1024:
                raise ValueError('Invalid request size')
            self.connection.settimeout(5)
            fields = json.loads(self.rfile.read(size))
            if (not isinstance(fields, dict) or set(fields) != required
                    or any(not isinstance(value, str) for value in fields.values())):
                raise ValueError('Invalid flash request')
        except (ValueError, OSError):
            self.send_error(400)
            return
        if not self.server.flash_lock.acquire(blocking=False):
            self.send_error(409, 'An AAT operation is in progress')
            return
        try:
            result = operation(fields)
        except ValueError:
            self.send_error(400, 'AAT inputs could not be verified')
            return
        except Exception:
            self.send_error(500, 'AAT operation failed. Check its local output.')
            return
        finally:
            self.server.flash_lock.release()
        data = json.dumps(result).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers.get('Host') != f'127.0.0.1:{self.server.server_port}':
            self.send_error(400)
            return
        if self.path == '/status':
            content_type = 'application/json'
            data = json.dumps(read_status(self.server.status_file)).encode()
        elif self.path == '/aat/build':
            content_type = 'application/json'
            data = json.dumps({'available': getattr(self.server, 'build', None) is not None}).encode()
        elif self.path == '/aat/flash':
            content_type = 'application/json'
            image = getattr(self.server, 'flash_image', None)
            data = json.dumps({'available': image is not None, 'image_name': image}).encode()
        elif self.path in ASSETS:
            name, content_type = ASSETS[self.path]
            data = (ASSET_ROOT / name).read_bytes()
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', content_type + '; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy',
                         "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, _format, *_args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('status_file', type=Path)
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--parent-pipe', action='store_true',
                        help='Stop accepting requests when the parent closes stdin')
    parser.add_argument('--aat-application', type=Path)
    parser.add_argument('--aat-backups', type=Path)
    parser.add_argument('--aat-approved-board', type=Path)
    parser.add_argument('--aat-build-output', type=Path)
    parser.add_argument('--aat-build-libraries', type=Path)
    parser.add_argument('--arduino-cli', default='arduino-cli')
    parser.add_argument('--esptool', default='esptool')
    args = parser.parse_args()
    if bool(args.aat_build_output) != bool(args.aat_build_libraries):
        parser.error('Provide both the AAT build output and pinned library folder')
    if args.aat_build_output and args.aat_build_output.exists():
        parser.error('Choose a new AAT build output directory')
    flash_inputs = (args.aat_application, args.aat_backups, args.aat_approved_board)
    if any(flash_inputs) and not all(flash_inputs):
        parser.error('Provide the AAT application, recovery folder, and local board approval file')
    if args.aat_application:
        from aat_flash import board_address, flash_port, flash_tools
        from aat_flash_plan import APPLICATION_CAPACITY, reviewed_image

        with args.aat_application.open('rb') as stream:
            application = stream.read(APPLICATION_CAPACITY + 1)
        try:
            with args.aat_approved_board.open('r', encoding='ascii') as approval:
                value = approval.read(33)
                if len(value) > 32:
                    raise ValueError('Board approval is too long')
                approved_address = board_address(value.strip())
        except (OSError, ValueError):
            parser.error('The local AAT board approval file is missing or invalid')
        try:
            _, image_name = reviewed_image(application)
            flash_tools()
        except ValueError as error:
            parser.error(str(error))
        args.aat_backups.mkdir(parents=True, exist_ok=True)

        def flash(fields):
            if board_address(fields['address']) != approved_address:
                raise ValueError('The chosen board does not match the local approval')
            backup = args.aat_backups / f'aat-app0-{uuid4().hex}.bin'
            return flash_port(fields['port'], model=fields['model'],
                              expected_mac=approved_address,
                              application=application, backup=backup)
    closing = Event()
    with ThreadingHTTPServer(('127.0.0.1', args.port), TrackerHandler) as server:
        server.status_file = args.status_file
        if args.aat_build_output:

            def build_candidate(_fields):
                builder = ASSET_ROOT.parent / 'tools' / 'build_crowpanel.py'
                return run_build([
                    sys.executable, '-B', str(builder), '--arduino-cli', args.arduino_cli,
                    '--esptool', args.esptool, '--libraries', str(args.aat_build_libraries),
                    str(args.aat_build_output),
                ], closing)

            server.build = build_candidate
        if args.aat_build_output or args.aat_application:
            server.flash_lock = Lock()
            server.daemon_threads = False
        if args.aat_application:
            server.flash = flash
            server.flash_image = image_name
        if args.parent_pipe:
            def watch_parent():
                while sys.stdin.buffer.read(1):
                    pass
                closing.set()
                server.shutdown()

            Thread(target=watch_parent, daemon=True).start()
        print(f'http://127.0.0.1:{server.server_port}/', flush=True)
        try:
            server.serve_forever()
        finally:
            closing.set()


if __name__ == '__main__':
    main()
